/*
 * Undo / redo history for the cue list timeline editor.
 *
 * Pure: no DOM, no network. The editor hands in snapshots of its state,
 * { cues: <string, the cues serialised>, selected: [keys] }, and gets them
 * back on undo and redo. Comparing the `cues` strings tells a real change
 * from a selection-only one.
 *
 * The history keeps a baseline (the state after the last committed change).
 * When the editor commits a new state, the baseline goes onto the undo stack
 * and the new state becomes the baseline. So the editor only has to call
 * commit() after it changes something, not before.
 *
 * Commits that share a tag within `coalesceMs` of each other (a run of arrow
 * presses, say) make one undo step.
 *
 * Loaded by templates/index.html as window.UndoHistory, and by
 * tests/js/undo_history.test.js under node (module.exports).
 */
(function (root, factory) {
    const api = factory();
    if (typeof module === 'object' && module.exports) module.exports = api;
    else root.UndoHistory = api;
})(typeof self !== 'undefined' ? self : this, function () {
    'use strict';

    function createHistory(opts) {
        const limit = (opts && opts.limit) || 100;
        const coalesceMs = (opts && opts.coalesceMs) || 1000;
        let undoStack = [], redoStack = [];
        let base = null;
        let lastTag = null, lastAt = -Infinity;

        return {
            /** Start over from `snap` (a timeline opened). */
            reset(snap) {
                undoStack = []; redoStack = [];
                base = snap; lastTag = null; lastAt = -Infinity;
            },

            /** Replace the baseline without an undo step (after a save reloads the same cues). */
            rebase(snap) { base = snap; lastTag = null; },

            /**
             * The editor changed something and `snap` is the new state.
             * Returns true when that made an undo step.
             */
            commit(snap, tag, now) {
                if (base && snap.cues === base.cues) { base = snap; return false; }   // selection only
                const t = Number.isFinite(now) ? now : Date.now();
                const merge = tag != null && tag === lastTag && t - lastAt <= coalesceMs && undoStack.length > 0;
                if (!merge && base) {
                    undoStack.push(base);
                    if (undoStack.length > limit) undoStack.shift();
                }
                redoStack = [];
                base = snap; lastTag = tag != null ? tag : null; lastAt = t;
                return !merge;
            },

            /** The state to go back to, or null. */
            undo() {
                if (!undoStack.length) return null;
                redoStack.push(base);
                base = undoStack.pop();
                lastTag = null;
                return base;
            },

            /** The state to go forward to, or null. */
            redo() {
                if (!redoStack.length) return null;
                undoStack.push(base);
                base = redoStack.pop();
                lastTag = null;
                return base;
            },

            canUndo() { return undoStack.length > 0; },
            canRedo() { return redoStack.length > 0; },
            sizes() { return { undo: undoStack.length, redo: redoStack.length }; },
        };
    }

    return { createHistory };
});
