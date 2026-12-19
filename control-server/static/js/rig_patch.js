/*
 * Rig patch: what the Fixtures panel (Settings) shows and suggests.
 *
 * Pure: no DOM, no network. Loaded by templates/index.html as
 * window.RigPatch, and by tests/js/rig_patch.test.js under node.
 *
 * Fixtures come as /api/fixtures lists them: universe and address from 0.
 * On screen both count from 1, as people say them. POST /api/fixtures
 * (fixture_patch.py) is the one that refuses an overlap; nextFree only fills
 * in a start address that will be accepted.
 */
(function (root, factory) {
    const api = factory();
    if (typeof module === 'object' && module.exports) module.exports = api;
    else root.RigPatch = api;
})(typeof self !== 'undefined' ? self : this, function () {
    'use strict';

    const DMX_CHANNELS = 512;   // matches fixture_patch.DMX_CHANNELS

    function width(f) {
        return Math.max(1, Number(f && f.channels) || 1);
    }

    /* "Chauvet SlimPAR 56", but "Generic RGB", not "Generic Generic RGB". */
    function label(manufacturer, model) {
        const maker = String(manufacturer || '').trim();
        const name = String(model || '').trim();
        if (maker && name.toLowerCase().startsWith(maker.toLowerCase())) return name;
        return [maker, name].filter(Boolean).join(' ');
    }

    /* "1–7" for seven channels from address 0; "13" for one. */
    function rangeText(address, channels) {
        const first = (Number(address) || 0) + 1;
        const n = Math.max(1, Number(channels) || 1);
        return n === 1 ? String(first) : `${first}–${first + n - 1}`;
    }

    /* "Universe 1 · 1–7" */
    function where(f) {
        return `Universe ${(Number(f.universe) || 0) + 1} · ${rangeText(f.address, width(f))}`;
    }

    /* The fixtures by universe, then address (a copy). */
    function sorted(fixtures) {
        return (fixtures || []).slice().sort((a, b) =>
            ((a.universe || 0) - (b.universe || 0)) || ((a.address || 0) - (b.address || 0)));
    }

    function clashes(fixtures, universe, first, need) {
        return (fixtures || []).some(f => (Number(f.universe) || 0) === universe
            && first < (Number(f.address) || 0) + width(f) && (Number(f.address) || 0) < first + need);
    }

    /* The lowest address (1 to 512) where *count* fixtures of *channels*
       fit in a row in *universe* (from 0), or null. */
    function nextFree(fixtures, universe, channels, count) {
        const need = Math.max(1, Number(channels) || 1) * Math.max(1, Number(count) || 1);
        for (let first = 0; first + need <= DMX_CHANNELS; first++) {
            if (!clashes(fixtures, universe, first, need)) return first + 1;
        }
        return null;
    }

    /* The sentence for a successful add: what went where. */
    function addedText(added) {
        if (!added || !added.length) return 'Nothing was added.';
        const first = added[0];
        const last = added[added.length - 1];
        const universe = (Number(first.universe) || 0) + 1;
        if (added.length === 1) return `Added ${first.name} at ${rangeText(first.address, width(first))}, universe ${universe}.`;
        return `Added ${added.length} fixtures at ${first.address + 1}–${last.address + width(last)}, universe ${universe}.`;
    }

    // "Removed Wash, and its levels in 2 scenes and its place in 1 group."
    function removedText(name, removed) {
        const r = removed || {};
        const count = (n, one, many) => `${n} ${n === 1 ? one : many}`;
        const parts = [];
        if (r.scenes) parts.push(`its levels in ${count(r.scenes, 'scene', 'scenes')}`);
        const places = [];
        if (r.effects) places.push(count(r.effects, 'effect', 'effects'));
        const groups = (r.groups || 0) + (r.channel_groups || 0);
        if (groups) places.push(count(groups, 'group', 'groups'));
        if (r.sliders) places.push(count(r.sliders, 'slider', 'sliders'));
        if (places.length) parts.push(`its place in ${places.join(', ')}`);
        return parts.length ? `Removed ${name}, and ${parts.join(' and ')}.` : `Removed ${name}.`;
    }

    return { DMX_CHANNELS, label, rangeText, where, sorted, nextFree, addedText, removedText };
});
