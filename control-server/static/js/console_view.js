/*
 * Console helpers: the swatch colour for a fixture and what the grand
 * master reaches.
 *
 * Pure: no DOM, no network. Loaded by templates/index.html as
 * window.ConsoleView, and by tests/js/console_view.test.js under node.
 *
 * The grand master dims every fixture by the same amount: a fixture with a
 * dimmer through its dimmer (its colour channels are kept out of the
 * master, see grand_master.py), one without through its colour channels.
 * masterScope() sorts the rig into those kinds for the hint under the fader.
 */
(function (root, factory) {
    const api = factory();
    if (typeof module === 'object' && module.exports) module.exports = api;
    else root.ConsoleView = api;
})(typeof self !== 'undefined' ? self : this, function () {
    'use strict';

    const COLOUR_ROLES = ['red', 'green', 'blue', 'white', 'warm', 'cool', 'amber', 'uv'];
    const MIX = {
        red: [255, 0, 0], green: [0, 255, 0], blue: [0, 0, 255], white: [255, 255, 255],
        warm: [255, 190, 120], cool: [210, 225, 255], amber: [255, 150, 0], uv: [110, 0, 200],
    };

    // { role: value } for one fixture from absolute channel values
    // (keys are 1-based channel numbers, as /api/channel_values sends them).
    // The first channel of a role wins.
    function roleValues(fixture, values) {
        const out = {};
        const base = (Number(fixture.universe) || 0) * 512 + (Number(fixture.address) || 0);
        for (const ci of fixture.channel_info || []) {
            if (!ci.role || ci.role in out) continue;
            const v = Number(values[String(base + ci.offset + 1)]);
            out[ci.role] = Number.isFinite(v) ? Math.max(0, Math.min(255, v)) : 0;
        }
        return out;
    }

    // Approximate on-stage colour as [r, g, b], or null when the fixture has
    // no colour channels (a plain dimmer: the caller shows its level instead).
    function swatchRgb(roles) {
        if (!COLOUR_ROLES.some(r => r in roles)) return null;
        const add = [0, 0, 0];
        for (const r of COLOUR_ROLES) {
            const v = roles[r];
            if (v) for (let i = 0; i < 3; i++) add[i] += v * MIX[r][i] / 255;
        }
        const dim = roles.dimmer != null ? roles.dimmer / 255 : 1;
        return add.map(v => Math.round(Math.min(255, v) * dim));
    }

    function hasRole(fixture, roles) {
        return (fixture.channel_info || []).some(ci => roles.includes(ci.role));
    }

    // How the grand master reaches each fixture.
    function masterScope(fixtures) {
        const out = { dimmer: [], colour: [], none: [] };
        for (const f of fixtures || []) {
            if (hasRole(f, ['dimmer'])) out.dimmer.push(f.id);
            else if (hasRole(f, COLOUR_ROLES)) out.colour.push(f.id);
            else out.none.push(f.id);
        }
        return out;
    }

    function plural(n, word) { return `${n} ${word}${n === 1 ? '' : 's'}`; }

    // One line for under the fader.
    function masterHint(fixtures) {
        const s = masterScope(fixtures);
        const parts = [];
        if (s.dimmer.length) parts.push(`${plural(s.dimmer.length, 'fixture')} through the dimmer`);
        if (s.colour.length) parts.push(`${plural(s.colour.length, 'fixture')} through colour (no dimmer)`);
        if (!parts.length && !s.none.length) return 'No fixtures yet.';
        let out = parts.length ? `Dims every light by the same amount: ${parts.join(', ')}.` : '';
        if (s.none.length) out += `${out ? ' ' : ''}${plural(s.none.length, 'fixture')} with no dimmer or colour ${s.none.length === 1 ? 'isn’t' : 'aren’t'} affected.`;
        return out;
    }

    return { roleValues, swatchRgb, masterScope, masterHint, COLOUR_ROLES };
});
