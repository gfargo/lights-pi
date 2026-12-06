/*
 * Stage names: fixture lists follow the Stage plan, left to right, and a
 * fixture's optional stage label ("L1", "Stage left wash") comes before its
 * QLC+ name. QLC+ ids and names are never changed.
 *
 * Pure: no DOM, no network. Loaded by templates/index.html as
 * window.StageNames, and by tests/js/stage_names.test.js under node.
 *
 * The server sends fixtures already in stage order with "stage_label"
 * (/api/fixtures?order=stage, /api/stage/colors); these helpers cover what
 * the browser does with them: names to show, id lists (a group's members)
 * put into stage order, and the Stage tab's "Number left to right".
 */
(function (root, factory) {
    const api = factory();
    if (typeof module === 'object' && module.exports) module.exports = api;
    else root.StageNames = api;
})(typeof self !== 'undefined' ? self : this, function () {
    'use strict';

    const LABEL_MAX = 24;   // matches stage_names.LABEL_MAX

    /* A label as the server stores it: whitespace collapsed, trimmed, at most LABEL_MAX characters. */
    function cleanLabel(text) {
        return String(text == null ? '' : text).split(/\s+/).filter(Boolean).join(' ').slice(0, LABEL_MAX).trim();
    }

    /*
     * "L1 · SlimPAR Pro H USB [8]", or the QLC+ name alone when there's no
     * label. The label is f.stage_label, or labels[id] when *labels* (a map
     * of fixture id to label, as the Stage tab edits it) is given.
     */
    function displayName(f, labels) {
        if (!f) return '';
        const name = f.name || ('Fixture ' + f.id);
        const own = labels ? labels[String(f.id)] : f.stage_label;
        const label = cleanLabel(own);
        return label ? `${label} · ${name}` : name;
    }

    /*
     * The stage label alone when there is one ("L1"), else the QLC+ name: for
     * tight spots such as a dot on the plan, where the full name goes in the
     * tooltip. *labels* as for displayName.
     */
    function shortName(f, labels) {
        if (!f) return '';
        const label = cleanLabel(labels ? labels[String(f.id)] : f.stage_label);
        return label || f.name || ('Fixture ' + f.id);
    }

    /*
     * *ids* in stage order: those in *order* (fixture ids left to right)
     * first, in that order; any others after, as given. Ids compare as strings.
     */
    function sortIds(ids, order) {
        const rank = new Map((order || []).map((id, i) => [String(id), i]));
        return (Array.isArray(ids) ? ids : [])
            .map((id, i) => [id, rank.has(String(id)) ? rank.get(String(id)) : Infinity, i])
            .sort((a, b) => (a[1] - b[1]) || (a[2] - b[2]))
            .map(e => e[0]);
    }

    /* Same as sortIds, for fixture objects. */
    function sortFixtures(fixtures, order) {
        const byId = new Map();
        (fixtures || []).forEach(f => byId.set(String(f.id), f));
        return sortIds((fixtures || []).map(f => String(f.id)), order).map(id => byId.get(id));
    }

    function placedAt(positions, id) {
        const p = (positions || {})[String(id)];
        return p && Number.isFinite(p.x) ? p : null;
    }

    /*
     * Fixture ids left to right on the plan (ties front to back), then the
     * unplaced ones in the order given: the order effects.order_fixtures
     * ("stage") and /api/fixtures?order=stage use.
     */
    function orderIds(fixtures, positions) {
        const list = (fixtures || []).map((f, i) => ({ id: String(f.id), i, p: placedAt(positions, f.id) }));
        list.sort((a, b) => {
            if (a.p && b.p) return (a.p.x - b.p.x) || ((Number(a.p.y) || 0) - (Number(b.p.y) || 0)) || (a.i - b.i);
            if (a.p || b.p) return a.p ? -1 : 1;
            return a.i - b.i;
        });
        return list.map(e => e.id);
    }

    /*
     * Labels prefix1, prefix2, … for the fixtures placed on the plan, left to
     * right. Unplaced fixtures keep whatever label they had.
     */
    function numberLeftToRight(fixtures, positions, existing, prefix) {
        const pre = prefix == null ? 'L' : String(prefix);
        const out = { ...(existing || {}) };
        orderIds(fixtures, positions)
            .filter(id => placedAt(positions, id))
            .forEach((id, i) => { out[id] = `${pre}${i + 1}`; });
        return out;
    }

    return { LABEL_MAX, cleanLabel, displayName, shortName, sortIds, sortFixtures, orderIds, numberLeftToRight };
});
