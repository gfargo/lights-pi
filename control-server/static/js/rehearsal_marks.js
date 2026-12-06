/*
 * Rehearsal markers: notes dropped at a moment during a cue list run.
 *
 * Pure: no DOM, no network. The timeline editor (templates/index.html) and
 * Show mode (templates/show.html) both use it to decide where a new marker
 * goes and how markers are listed and drawn. The server keeps them per cue
 * list (/api/cue_lists/<id>/marks, rehearsal_marks.py); they are never cues.
 *
 * Loaded by the pages as window.RehearsalMarks, and by
 * tests/js/rehearsal_marks.test.js under node (module.exports).
 */
(function (root, factory) {
    const api = factory();
    if (typeof module === 'object' && module.exports) module.exports = api;
    else root.RehearsalMarks = api;
})(typeof self !== 'undefined' ? self : this, function () {
    'use strict';

    /**
     * Where a marker dropped now should land, in priority order:
     *   the cue list running on the rig (the real run being rehearsed),
     *   the virtual rig while it plays,
     *   the cursor.
     * Returns { ms, source: 'rig' | 'virtual' | 'cursor' }.
     */
    function markTime({ liveMs = null, virtualMs = null, virtualPlaying = false, cursorMs = null } = {}) {
        const ok = (v) => typeof v === 'number' && Number.isFinite(v);
        if (ok(liveMs)) return { ms: Math.max(0, Math.round(liveMs)), source: 'rig' };
        if (virtualPlaying && ok(virtualMs)) return { ms: Math.max(0, Math.round(virtualMs)), source: 'virtual' };
        return { ms: ok(cursorMs) ? Math.max(0, Math.round(cursorMs)) : 0, source: 'cursor' };
    }

    /** 61250 → "1:01.2" (tenths), or "1:01" with whole = true. */
    function clock(ms, whole = false) {
        const n = Math.max(0, Number(ms) || 0);
        const t = whole ? Math.floor(n / 1000) : Math.floor(n / 100) / 10;
        const m = Math.floor(t / 60);
        const s = t - m * 60;
        const ss = whole ? String(Math.floor(s)).padStart(2, '0') : s.toFixed(1).padStart(4, '0');
        return `${m}:${ss}`;
    }

    /** Markers in time order; resolved ones dropped unless showResolved. */
    function visible(marks, showResolved) {
        const list = Array.isArray(marks) ? marks.filter(m => m && Number.isFinite(m.at_ms)) : [];
        return list.filter(m => showResolved || !m.resolved).sort((a, b) => a.at_ms - b.at_ms || a.id - b.id);
    }

    /** { total, open, resolved } */
    function counts(marks) {
        const list = Array.isArray(marks) ? marks : [];
        const open = list.filter(m => m && !m.resolved).length;
        return { total: list.length, open, resolved: list.length - open };
    }

    /** "3 notes to look at" / "No open notes" for headings and Show mode. */
    function summaryText(marks) {
        const c = counts(marks);
        if (!c.total) return 'No rehearsal notes yet';
        const open = c.open ? `${c.open} to look at` : 'All looked at';
        return c.resolved && c.open ? `${open} · ${c.resolved} done` : open;
    }

    /** Positions along a bar of totalMs, as percentages 0–100 (open markers only by default). */
    function positions(marks, totalMs, showResolved = false) {
        const total = Number(totalMs);
        if (!(total > 0)) return [];
        return visible(marks, showResolved).map(m => ({
            id: m.id, resolved: !!m.resolved, note: m.note || '',
            pct: Math.min(100, Math.max(0, m.at_ms / total * 100)),
        }));
    }

    /**
     * The open marker the playback just passed, within windowMs, for Show
     * mode's "noted here" line. null when none.
     */
    function justPassed(marks, ms, windowMs = 6000) {
        let best = null;
        for (const m of visible(marks, false)) {
            if (m.at_ms <= ms && ms - m.at_ms <= windowMs) best = m;
        }
        return best;
    }

    /** The next open marker after ms (strictly), or null. */
    function nextAfter(marks, ms) {
        return visible(marks, false).find(m => m.at_ms > ms + 1) || null;
    }

    return { markTime, clock, visible, counts, summaryText, positions, justPassed, nextAfter };
});
