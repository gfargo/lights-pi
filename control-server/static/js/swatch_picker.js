/*
 * The swatch picker's pure logic: which colour chips an option shows, and
 * how the keyboard moves through the list.
 *
 * Pure: no DOM, no network. index.html draws the dropdown (a button and a
 * listbox over a hidden native <select>, which keeps the value) and asks
 * these functions what to show and where a key goes, so they can be tested
 * under node.
 *
 * Loaded by templates/index.html as window.SwatchPicker, and by
 * tests/js/swatch_picker.test.js under node (module.exports).
 *
 * Colours come from the server: /api/scenes and /api/palettes give each
 * scene or palette a "colors" list, one "#rrggbb" (or null: no colour) per
 * fixture it sets, worked out from its RGB/W/amber/dimmer levels.
 */
(function (root, factory) {
    const api = factory();
    if (typeof module === 'object' && module.exports) module.exports = api;
    else root.SwatchPicker = api;
})(typeof self !== 'undefined' ? self : this, function () {
    'use strict';

    const HEX = /^#[0-9a-f]{6}$/;
    const OFF = 'off';

    /** "#RRGGBB" (any case) → "#rrggbb"; anything else → null. */
    function normHex(c) {
        const s = typeof c === 'string' ? c.trim().toLowerCase() : '';
        return HEX.test(s) ? s : null;
    }

    /** Relative luminance 0–1 (sRGB), for deciding which chips need an outline. */
    function luminance(hex) {
        const h = normHex(hex);
        if (!h) return 0;
        const lin = i => {
            const v = parseInt(h.slice(i, i + 2), 16) / 255;
            return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4);
        };
        return 0.2126 * lin(1) + 0.7152 * lin(3) + 0.0722 * lin(5);
    }

    /** True when a chip would vanish on a dark background: no colour, black or very dim. */
    function isDim(hex) {
        return !normHex(hex) || luminance(hex) < 0.02;
    }

    /*
     * The chips one option shows. *colors* is one entry per fixture (hex or
     * null). When they fit in *max*, each fixture gets its own chip in rig
     * order, like the scene tiles; fixtures left without colour (null or
     * black) show as 'off'. When there are more fixtures than chips,
     * identical colours collapse (first-seen order), the 'off' fixtures into
     * one chip at the end, and *more* counts the colours left out.
     * Returns { chips: [hex | 'off'], more, fixtures }.
     */
    function chips(colors, max) {
        const limit = Math.max(1, max || 6);
        const list = Array.isArray(colors) ? colors : [];
        const one = c => { const h = normHex(c); return !h || h === '#000000' ? OFF : h; };
        if (list.length <= limit) return { chips: list.map(one), more: 0, fixtures: list.length };
        const seen = new Set();
        const out = [];
        let off = false;
        for (const c of list) {
            const h = one(c);
            if (h === OFF) { off = true; continue; }
            if (!seen.has(h)) { seen.add(h); out.push(h); }
        }
        if (off) out.push(OFF);
        const shown = out.length > limit ? out.slice(0, limit - 1) : out;
        return { chips: shown, more: out.length - shown.length, fixtures: list.length };
    }

    /** Colours as stored in an <option data-colors>: "#ff0000 #00ff00 -" ('-' for no colour). */
    function encode(colors) {
        return (Array.isArray(colors) ? colors : []).map(c => normHex(c) || '-').join(' ');
    }

    function decode(attr) {
        return String(attr || '').split(/[\s,]+/).filter(Boolean).map(c => normHex(c));
    }

    /*
     * Where a key moves the active option. *disabled* marks options that
     * can't be picked (they're skipped). PageUp/PageDown jump *page* options.
     * Returns the new index, or null when the key isn't a move.
     */
    function moveIndex(key, index, count, disabled, page) {
        if (!count) return null;
        const dis = i => !!(disabled && disabled[i]);
        const first = () => { for (let i = 0; i < count; i++) if (!dis(i)) return i; return -1; };
        const last = () => { for (let i = count - 1; i >= 0; i--) if (!dis(i)) return i; return -1; };
        const from = index == null || index < 0 || index >= count ? -1 : index;
        const step = (start, dir, n) => {
            let at = start;
            let moved = start;
            for (let left = n; left > 0;) {
                at += dir;
                if (at < 0 || at >= count) break;
                if (!dis(at)) { moved = at; left--; }
            }
            return moved;
        };
        let out;
        switch (key) {
            case 'Home': out = first(); break;
            case 'End': out = last(); break;
            case 'ArrowDown': out = from < 0 ? first() : step(from, 1, 1); break;
            case 'ArrowUp': out = from < 0 ? last() : step(from, -1, 1); break;
            case 'PageDown': out = from < 0 ? first() : step(from, 1, page || 10); break;
            case 'PageUp': out = from < 0 ? first() : step(from, -1, page || 10); break;
            default: return null;
        }
        return out < 0 ? from : out;
    }

    /*
     * Type to jump. *labels* are the options' names, *buffer* what's been
     * typed lately, *from* the active option. Typing the same letter again
     * cycles through the names starting with it, as a native <select> does;
     * otherwise the first name (after *from*, wrapping) that starts with the
     * buffer wins. Returns the index, or -1 when nothing matches.
     */
    function typeahead(labels, buffer, from, disabled) {
        const q = String(buffer || '').toLowerCase();
        const n = labels ? labels.length : 0;
        if (!q || !n) return -1;
        const dis = i => !!(disabled && disabled[i]);
        const same = q.length > 1 && [...q].every(ch => ch === q[0]);
        const needle = same ? q[0] : q;
        // A fresh single letter, or a repeated one, looks past the current option;
        // a longer prefix may stay on it.
        const startOffset = needle.length === 1 ? 1 : 0;
        const start = from == null || from < 0 ? 0 : from + startOffset;
        for (let k = 0; k < n; k++) {
            const i = (start + k) % n;
            if (dis(i)) continue;
            if (String(labels[i]).toLowerCase().trim().startsWith(needle)) return i;
        }
        return -1;
    }

    /** A rough name for a colour ("red", "warm white", "dim blue"), for screen readers and tooltips. */
    function colorName(hex) {
        const h = normHex(hex);
        if (!h || h === '#000000') return 'off';
        const r = parseInt(h.slice(1, 3), 16) / 255;
        const g = parseInt(h.slice(3, 5), 16) / 255;
        const b = parseInt(h.slice(5, 7), 16) / 255;
        const max = Math.max(r, g, b);
        const min = Math.min(r, g, b);
        const sat = max === 0 ? 0 : (max - min) / max;
        const dim = max < 0.45 ? 'dim ' : '';
        // Pale tints (Lights ON's #ffdcdc) read as white, not as their hue.
        if (sat < 0.2) return max < 0.15 ? 'off' : dim + 'white';
        let hue;
        const d = max - min;
        if (max === r) hue = ((g - b) / d + 6) % 6;
        else if (max === g) hue = (b - r) / d + 2;
        else hue = (r - g) / d + 4;
        hue *= 60;
        // Tungsten (2700 K is #ffa757) reads as warm white, not orange.
        if (sat < 0.7 && hue >= 15 && hue < 55) return dim + 'warm white';
        if (sat < 0.3 && hue >= 180 && hue < 260) return dim + 'cool white';
        const names = [[12, 'red'], [40, 'orange'], [70, 'amber'], [160, 'green'], [200, 'cyan'],
            [255, 'blue'], [285, 'violet'], [330, 'magenta'], [350, 'pink'], [360, 'red']];
        for (const [upTo, name] of names) if (hue < upTo) return dim + name;
        return dim + 'red';
    }

    /** "2 fixtures: red, blue" (or "4 steps: …" with unit 'step'): what a screen reader hears for an option's chips. */
    function describe(colors, unit) {
        const list = Array.isArray(colors) ? colors : [];
        const noun = unit || 'fixture';
        if (!list.length) return '';
        const names = [];
        for (const c of list) {
            const n = colorName(c);
            if (!names.includes(n)) names.push(n);
        }
        return `${list.length} ${noun}${list.length === 1 ? '' : 's'}: ${names.join(', ')}`;
    }

    /*
     * Live colours by fixture id, from /api/stage/colors' fixtures
     * ({id, rgb: [r, g, b] | null, level}). A fixture with no colour channels
     * shows as grey at its level, so a lit dimmer-only light still reads as
     * on; an unlit one is '#000000' (an 'off' chip).
     */
    function liveColors(fixtures) {
        const hex2 = v => Math.max(0, Math.min(255, Math.round(Number(v) || 0))).toString(16).padStart(2, '0');
        const out = new Map();
        for (const f of Array.isArray(fixtures) ? fixtures : []) {
            if (!f || f.id == null) continue;
            const rgb = Array.isArray(f.rgb) && f.rgb.length >= 3 ? f.rgb : null;
            const hex = rgb ? '#' + rgb.slice(0, 3).map(hex2).join('') : '#' + hex2(f.level).repeat(3);
            out.set(String(f.id), hex);
        }
        return out;
    }

    /* One live colour per fixture id in *ids*, in that order (null for a fixture the rig didn't report). */
    function groupColors(ids, live) {
        return (Array.isArray(ids) ? ids : []).map(id => (live && live.get(String(id))) || null);
    }

    /* *ids* in stage *order* (fixture ids left to right) first, any others after as given; as StageNames.sortIds. */
    function stageSort(ids, order) {
        const rank = new Map((order || []).map((id, i) => [String(id), i]));
        return (Array.isArray(ids) ? ids : [])
            .map((id, i) => [id, rank.has(String(id)) ? rank.get(String(id)) : Infinity, i])
            .sort((a, b) => (a[1] - b[1]) || (a[2] - b[2]))
            .map(e => e[0]);
    }

    /*
     * The live colours one option of a live picker shows, from *live*
     * (liveColors' Map). *kind* 'group': the option's value names a group in
     * *groups* ([{name, fixtures: [ids]}]), or '' for every fixture in
     * *order*; a group's fixtures show in stage *order*. *kind* 'fixture': the
     * value is a fixture id, one chip. [] when there's nothing to show: no
     * live colours yet, a group that isn't there, a placeholder option or a
     * fixture the rig didn't report.
     */
    function liveOptionColors(kind, value, live, groups, order) {
        if (!live) return [];
        const v = value == null ? '' : String(value);
        if (kind === 'fixture') {
            const c = v !== '' && live.get(v);
            return c ? [c] : [];
        }
        if (kind !== 'group') return [];
        if (v === '') return groupColors(order || [], live);
        const g = (groups || []).find(x => x && String(x.name) === v);
        return g ? groupColors(stageSort(g.fixtures, order), live) : [];
    }

    /*
     * Bring a picker's options up to date with a list fetched again from the
     * server (a scene saved from a phone, a chase recoloured by the AI).
     * *options* are the picker's [{value, label}]; *items* the fresh
     * [{value, label, colors}], value already as the picker keys it (id or
     * name, as a string). Returns { update: [{index, colors, label?}],
     * add: [{value, label, colors}] }: new colours for options still on the
     * list (and their new name when *renames*: keyed by id, so a rename shows),
     * and items the picker doesn't have yet, in list order. Options the list
     * no longer has are left alone: one may be the cue's saved, now missing,
     * value, and placeholders ("— pick a scene —") aren't on any list.
     */
    function syncPlan(options, items, renames) {
        const byValue = new Map();
        (Array.isArray(items) ? items : []).forEach(it => {
            if (it && it.value != null && !byValue.has(String(it.value))) byValue.set(String(it.value), it);
        });
        const have = new Set();
        const update = [];
        (Array.isArray(options) ? options : []).forEach((o, index) => {
            const v = String(o && o.value != null ? o.value : '');
            have.add(v);
            const it = v !== '' && byValue.get(v);
            if (!it) return;
            const u = { index, colors: Array.isArray(it.colors) ? it.colors : [] };
            if (renames && it.label != null && String(it.label) !== String(o.label)) u.label = String(it.label);
            update.push(u);
        });
        const add = [];
        for (const [v, it] of byValue) {
            if (v !== '' && !have.has(v)) add.push({ value: v, label: String(it.label != null ? it.label : v), colors: Array.isArray(it.colors) ? it.colors : [] });
        }
        return { update, add };
    }

    return { normHex, luminance, isDim, chips, encode, decode, moveIndex, typeahead, colorName, describe, liveColors, groupColors, liveOptionColors, syncPlan, OFF };
});
