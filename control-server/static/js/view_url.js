/*
 * View URL: which tab and which sub-view (an open timeline or cue stack) the
 * page shows, read from and written to the query string, so a refresh or a
 * shared link lands in the same place and Back closes the sub-view.
 *
 *   ?tab=cuelists                  the Show tab's lists
 *   ?tab=cuelists&timeline=12      timeline (cue list) 12 open in its editor
 *   ?tab=cuelists&stack=3          cue stack 3 open in its editor
 *   &look=palette:SW%20Red         the look editor drawer open on a palette
 *   &look=scene:Lights%20ON        ... or on a scene (any tab: it's a drawer)
 *
 * Old links (?tab=<name> alone) mean what they always did. A sub-view
 * without a tab implies the tab it lives on. Other query parameters are
 * left alone.
 *
 * Pure: no DOM, no history. Loaded by templates/index.html as
 * window.ViewUrl, and by tests/js/view_url.test.js under node.
 */
(function (root, factory) {
    const api = factory();
    if (typeof module === 'object' && module.exports) module.exports = api;
    else root.ViewUrl = api;
})(typeof self !== 'undefined' ? self : this, function () {
    'use strict';

    // Sub-view kind → the query key it uses and the tab it lives on.
    const SUB_VIEWS = {
        timeline: { key: 'timeline', tab: 'cuelists' },
        stack: { key: 'stack', tab: 'cuelists' },
    };
    const KINDS = Object.keys(SUB_VIEWS);
    const LOOK_KINDS = ['palette', 'scene'];
    const LOOK_NAME_MAX = 200;

    /* "palette:SW Red" → { kind: 'palette', name: 'SW Red' }, or null. */
    function parseLook(text) {
        const s = String(text == null ? '' : text);
        const i = s.indexOf(':');
        if (i < 0) return null;
        const kind = s.slice(0, i), name = s.slice(i + 1).trim();
        if (LOOK_KINDS.indexOf(kind) === -1 || !name || name.length > LOOK_NAME_MAX) return null;
        return { kind, name };
    }

    function lookText(look) {
        const l = look && parseLook(`${look.kind}:${look.name}`);
        return l ? `${l.kind}:${l.name}` : null;
    }

    function toParams(search) {
        if (search && typeof search === 'object' && typeof search.get === 'function') return new URLSearchParams(search.toString());
        return new URLSearchParams(String(search == null ? '' : search));
    }

    /* A positive whole-number id, or null ("12" → 12; "0", "-1", "x", "1.5" → null). */
    function parseId(text) {
        const s = String(text == null ? '' : text).trim();
        if (!/^\d{1,9}$/.test(s)) return null;
        const n = Number(s);
        return n > 0 ? n : null;
    }

    /*
     * { tab, sub, look } from a query string. tab is null when missing or
     * not in validTabs (when given); sub is { kind, id } or null. With two
     * sub-view keys the first in KINDS order wins. A sub-view on a tab other
     * than its own is ignored. look is { kind, name } or null, on any tab.
     */
    function parse(search, validTabs) {
        const p = toParams(search);
        let tab = p.get('tab');
        if (tab != null && validTabs && validTabs.indexOf(tab) === -1) tab = null;
        let sub = null;
        for (const kind of KINDS) {
            const id = parseId(p.get(SUB_VIEWS[kind].key));
            if (id != null) { sub = { kind, id }; break; }
        }
        if (sub) {
            const home = SUB_VIEWS[sub.kind].tab;
            if (tab == null) tab = home;
            else if (tab !== home) sub = null;
        }
        return { tab: tab || null, sub, look: parseLook(p.get('look')) };
    }

    /*
     * The query string (with its leading "?", or "" when empty) for
     * view = { tab, sub, look }, keeping every unrelated parameter in
     * *search*. The sub-view is written only when tab is the tab it lives on.
     */
    function build(search, view) {
        const p = toParams(search);
        const v = view || {};
        for (const kind of KINDS) p.delete(SUB_VIEWS[kind].key);
        p.delete('look');
        if (v.tab) p.set('tab', v.tab);
        const sub = v.sub;
        if (sub && SUB_VIEWS[sub.kind] && parseId(sub.id) != null && (!v.tab || v.tab === SUB_VIEWS[sub.kind].tab)) {
            p.set(SUB_VIEWS[sub.kind].key, String(parseId(sub.id)));
        }
        const look = lookText(v.look);
        if (look) p.set('look', look);
        // Names keep spaces readable as %20 rather than +.
        const s = p.toString().replace(/\+/g, '%20');
        return s ? '?' + s : '';
    }

    function sameSub(a, b) {
        if (!a || !b) return !a && !b;
        return a.kind === b.kind && Number(a.id) === Number(b.id);
    }

    /*
     * What to do when the URL changes under an open page (Back / Forward):
     * from the sub-view that is open now to the one the URL names.
     * Returns { close: bool, open: { kind, id } | null }.
     */
    function transition(openSub, urlSub) {
        if (sameSub(openSub, urlSub)) return { close: false, open: null };
        return { close: !!openSub, open: urlSub ? { kind: urlSub.kind, id: Number(urlSub.id) } : null };
    }

    function sameLook(a, b) {
        if (!a || !b) return !a && !b;
        return a.kind === b.kind && a.name === b.name;
    }

    /* The look drawer's version of transition: { close, open: { kind, name } | null }. */
    function lookTransition(openLook, urlLook) {
        if (sameLook(openLook, urlLook)) return { close: false, open: null };
        return { close: !!openLook, open: urlLook ? { kind: urlLook.kind, name: urlLook.name } : null };
    }

    return { SUB_VIEWS, LOOK_KINDS, parse, build, parseId, parseLook, sameSub, sameLook, transition, lookTransition };
});
