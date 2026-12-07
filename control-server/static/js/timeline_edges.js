/*
 * Edge (boundary) maths for the cue lane on the timeline.
 *
 * A cue has no end time of its own: it holds until the next cue starts. So
 * the right edge of one block and the left edge of the next are the same
 * line, a boundary, and both are the later cue's at_ms. Dragging either edge
 * moves that boundary. The last cue's right edge isn't a boundary (nothing
 * starts there), so it can't be dragged. Alt/Option-dragging a boundary
 * sets the fade of the cue that starts there instead (clampFade).
 *
 * Pure: no DOM, no network. Loaded by templates/index.html as
 * window.TimelineEdges, and by tests/js/timeline_edges.test.js under node.
 */
(function (root, factory) {
    const api = factory();
    if (typeof module === 'object' && module.exports) module.exports = api;
    else root.TimelineEdges = api;
})(typeof self !== 'undefined' ? self : this, function () {
    'use strict';

    // How close (px) the pointer must be to a boundary to grab it.
    const TOLERANCE_PX = { mouse: 6, pen: 8, touch: 20 };

    function toleranceFor(pointerType) {
        return TOLERANCE_PX[pointerType] || TOLERANCE_PX.mouse;
    }

    /**
     * startsPx: each cue's left edge in px, in time order.
     * Returns the index of the boundary nearest x within tolerance, or -1.
     * Ties (two cues at the same time) go to the later cue, the one drawn on top.
     */
    function edgeAt(x, startsPx, tolerance) {
        let best = -1, bestD = Infinity;
        for (let i = 0; i < startsPx.length; i++) {
            const d = Math.abs(x - startsPx[i]);
            if (d <= tolerance && d <= bestD) { best = i; bestD = d; }
        }
        return best;
    }

    /**
     * Where a boundary may go: strictly between its neighbours' starts, keeping
     * minGap ms clear of each so cues never cross or stack. prevMs / nextMs are
     * null when there's no neighbour on that side; time never goes below 0.
     * Returns the clamped ms, or null when there's no room to move at all.
     */
    function clampBoundary(ms, prevMs, nextMs, minGap) {
        const gap = Math.max(0, minGap || 0);
        const lo = prevMs == null ? 0 : prevMs + gap;
        const hi = nextMs == null ? Infinity : nextMs - gap;
        if (lo > hi) return null;
        return Math.min(hi, Math.max(lo, ms));
    }

    // Longest fade the cue editor accepts (the inspector's 0 to 3600 s).
    const MAX_FADE_MS = 3600 * 1000;

    /**
     * Alt-drag on a boundary sets the fade of the cue that starts there. The
     * fade can't be negative, nor outlast the cue (lengthMs: up to the next
     * cue's start; null for the last cue, which only has the overall cap).
     */
    function clampFade(ms, lengthMs) {
        const max = lengthMs == null ? MAX_FADE_MS : Math.min(MAX_FADE_MS, Math.max(0, lengthMs));
        return Math.min(max, Math.max(0, ms));
    }

    /** The kinds of cue that take a fade (the inspector's Fade field). An
     *  effect's start crossfades from the look into the effect, its stop
     *  from the effect back to the look. */
    function fadeable(kind) {
        return kind === 'scene' || kind === 'palette' || kind === 'effect_start' || kind === 'effect_stop';
    }

    return { TOLERANCE_PX, MAX_FADE_MS, toleranceFor, edgeAt, clampBoundary, clampFade, fadeable };
});
