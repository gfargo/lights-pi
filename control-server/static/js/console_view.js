/*
 * Console helpers: the colour a fixture puts out, the card tint that shows
 * it, and what the grand master reaches.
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

    // { role: value } for one fixture from absolute channel values
    // (keys are 1-based channel numbers, as /api/channel_values sends them).
    // A role on several channels keeps its highest value, as the server does.
    function roleValues(fixture, values) {
        const out = {};
        const base = (Number(fixture.universe) || 0) * 512 + (Number(fixture.address) || 0);
        for (const ci of fixture.channel_info || []) {
            if (!ci.role) continue;
            const v = Number(values[String(base + ci.offset + 1)]);
            const c = Number.isFinite(v) ? Math.max(0, Math.min(255, v)) : 0;
            out[ci.role] = Math.max(out[ci.role] || 0, c);
        }
        return out;
    }

    // Python's round(): halves go to the even neighbour. Keeps liveRgb
    // identical to the server's maths, not one step off on .5 values.
    function pyRound(x) {
        const f = Math.floor(x), d = x - f;
        if (d > 0.5) return f + 1;
        if (d < 0.5) return f;
        return f % 2 === 0 ? f : f + 1;
    }

    // Black-body colour at *kelvin* (Tanner Helland), as app.py's _cct_to_rgb.
    function cctToRgb(kelvin) {
        const t = Math.max(1000, Math.min(40000, Number(kelvin))) / 100;
        const r = t <= 66 ? 255 : 329.698727446 * Math.pow(t - 60, -0.1332047592);
        const g = t <= 66 ? 99.4708025861 * Math.log(t) - 161.1195681661
            : 288.1221695283 * Math.pow(t - 60, -0.0755148492);
        const b = t >= 66 ? 255 : t <= 19 ? 0 : 138.5177312231 * Math.log(t - 10) - 305.0447927307;
        return [r, g, b].map(v => Math.max(0, Math.min(255, pyRound(v))));
    }
    const WWA_WARM_K = 2700, WWA_COOL_K = 6500;

    // The colour a fixture puts out as [r, g, b], from its { role: value }.
    // A port of app.py's _fixture_values_to_rgb (Stage dots, scene and
    // picker swatches, the virtual rig use that one): RGB plus white,
    // amber and UV, or a warm/cool white mix, scaled by the dimmer. Null
    // when the fixture has no colour channels and no dimmer (a fog fan).
    // tests/fixtures/live_colour_cases.json keeps the two in step.
    function liveRgb(roles) {
        roles = roles || {};
        const dim = roles.dimmer != null ? roles.dimmer / 255 : 1;
        const get = k => roles[k] || 0;
        if (['red', 'green', 'blue', 'uv'].some(k => k in roles)) {
            const w = get('white'), a = get('amber'), uv = get('uv');
            let r = Math.min(255, get('red') + w), g = Math.min(255, get('green') + w), b = Math.min(255, get('blue') + w);
            r = Math.min(255, r + a);
            g = Math.min(255, g + pyRound(a * 191 / 255));
            r = Math.min(255, r + pyRound(uv * 110 / 255));
            b = Math.min(255, b + pyRound(uv * 200 / 255));
            return [r, g, b].map(v => pyRound(v * dim));
        }
        if ('warm' in roles || 'cool' in roles) {
            const warm = get('warm') / 255, cool = get('cool') / 255, amber = get('amber') / 255;
            const total = warm + cool + amber;
            if (total === 0) return null;
            const wc = warm + cool;
            const warmFrac = wc > 0 ? warm / wc : 1;
            const [br, bg, bb] = cctToRgb(WWA_WARM_K + (1 - warmFrac) * (WWA_COOL_K - WWA_WARM_K));
            const r = Math.min(255, br + pyRound(amber * 255));
            const g = Math.min(255, bg + pyRound(amber * 191));
            const scale = Math.min(1, total) * dim;
            return [r, g, bb].map(v => pyRound(v * scale));
        }
        if ('dimmer' in roles) { const v = pyRound(255 * dim); return [v, v, v]; }
        return null;
    }

    // Header swatch: the faders' colour, or null for a fixture with no
    // colour channel and no dimmer (the caller shows its level as grey).
    function swatchRgb(roles) { return liveRgb(roles); }

    /* Card tint for a fixture putting out *rgb*, after a grand master of *gm*
       (0-255). The hue always shows at full strength so a dim light still
       reads as its colour; how bright it is sets the wash's opacity, from
       TINT_MIN to TINT_MAX. TINT_MAX is low enough that --paper-60 text keeps
       4.5:1 over the strongest wash of any colour, white included (tested).
       Null when the light is off (no channel at 10 or more, as the Stage
       tab's dots): the card stays plain. */
    const TINT_MIN = 0.07, TINT_MAX = 0.22, LIT_AT = 10;
    function cardTint(rgb, gm) {
        if (!Array.isArray(rgb) || rgb.length < 3) return null;
        const g = gm == null || !Number.isFinite(Number(gm)) ? 255 : Math.max(0, Math.min(255, Number(gm)));
        const out = rgb.slice(0, 3).map(v => Math.max(0, Math.min(255, Number(v) || 0)) * g / 255);
        const peak = Math.max(...out);
        if (peak < LIT_AT) return null;
        const level = peak / 255;
        return {
            rgb: out.map(v => Math.round(v)),
            hue: out.map(v => Math.round(v * 255 / peak)),
            level: Math.round(level * 1000) / 1000,
            alpha: Math.round((TINT_MIN + (TINT_MAX - TINT_MIN) * level) * 1000) / 1000,
        };
    }

    /* Console poll pacing. /api/channel_values is read every POLL_SLOW_MS
       while the rig is still, and every POLL_FAST_MS while it is moving (an
       effect, chase, fade, audio react), so the tints keep up. *quiet* is
       how many reads in a row came back unchanged; the pace drops back to
       slow after POLL_SETTLE of them. */
    const POLL_FAST_MS = 400, POLL_SLOW_MS = 2000, POLL_SETTLE = 5;
    function nextPollMs(quiet) { return quiet < POLL_SETTLE ? POLL_FAST_MS : POLL_SLOW_MS; }

    // Do two { channel: value } reads differ? Missing counts as 0.
    function valuesChanged(a, b) {
        a = a || {}; b = b || {};
        for (const k in a) if ((+a[k] || 0) !== (+b[k] || 0)) return true;
        for (const k in b) if (!(k in a) && (+b[k] || 0) !== 0) return true;
        return false;
    }

    // WCAG contrast between two [r, g, b] colours; *over* lays *rgb* at
    // *alpha* over *bg*. Used by the tests to prove the tint stays readable.
    function over(rgb, alpha, bg) { return rgb.map((v, i) => v * alpha + bg[i] * (1 - alpha)); }
    function luminance(rgb) {
        const lin = v => { v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); };
        const [r, g, b] = rgb.map(lin);
        return 0.2126 * r + 0.7152 * g + 0.0722 * b;
    }
    function contrast(a, b) {
        const la = luminance(a), lb = luminance(b);
        return (Math.max(la, lb) + 0.05) / (Math.min(la, lb) + 0.05);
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

    return { roleValues, liveRgb, cctToRgb, swatchRgb, cardTint, over, contrast, masterScope, masterHint, nextPollMs, valuesChanged, COLOUR_ROLES, TINT_MAX, POLL_FAST_MS, POLL_SLOW_MS, POLL_SETTLE };
});
