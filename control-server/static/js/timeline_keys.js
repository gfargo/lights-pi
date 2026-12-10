/*
 * Keyboard shortcuts for the cue list timeline and the virtual rig drawer.
 *
 * Pure: no DOM, no network. index.html builds a small context from the page
 * (which views are open, whether focus is in a text field, what's selected)
 * and asks routeKey() what a key should do; it then runs the action. Keeping
 * the decision here means it can be tested under node.
 *
 * Loaded by templates/index.html as window.TimelineKeys, and by
 * tests/js/timeline_keys.test.js under node (module.exports).
 *
 * Space never starts the live cue list on the Pi. With the virtual rig open
 * it plays or pauses the drawer (song included, in this browser only). With
 * the timeline open and the cue list already running on the rig, it pauses
 * and resumes it, as the visible Pause button does. Otherwise it opens the
 * virtual rig and plays from the cursor.
 */
(function (root, factory) {
    const api = factory();
    if (typeof module === 'object' && module.exports) module.exports = api;
    else root.TimelineKeys = api;
})(typeof self !== 'undefined' ? self : this, function () {
    'use strict';

    // <input> types where Space isn't typing: let the shortcut have it.
    // Checkboxes and radios keep Space, it's how they toggle.
    const NON_TEXT_INPUTS = new Set(['button', 'submit', 'reset', 'range', 'image']);

    /** True when keys belong to the focused element (text entry, selects, contenteditable). */
    function isTypingTarget(el) {
        if (!el) return false;
        if (el.isContentEditable) return true;
        const tag = String(el.tagName || '').toUpperCase();
        if (tag === 'TEXTAREA' || tag === 'SELECT') return true;
        // Custom dropdowns (the swatch picker) take arrows, letters and Space like a <select>.
        const role = typeof el.getAttribute === 'function' ? el.getAttribute('role') : el.role;
        if (role === 'combobox' || role === 'listbox') return true;
        if (tag === 'INPUT') return !NON_TEXT_INPUTS.has(String(el.type || 'text').toLowerCase());
        return false;
    }

    /*
     * key: { key, shift, mod (Ctrl or ⌘), alt }
     * ctx: {
     *   timeline    the timeline editor is open and on screen
     *   rig         the virtual rig drawer is open
     *   typing      focus is in a text field (isTypingTarget)
     *   textEntry   focus is where ⌘Z undoes typing (isTextEntry)
     *   overlay     a modal, sheet or drawer covers the page
     *   menu        the cue's context menu is open
     *   selection   number of selected cues
     *   section     a section of the song is selected (or being selected)
     *   live        the cue list runs on the rig: 'running' | 'paused' | null
     *   fixture     a fixture's details are showing in the rig drawer
     * }
     * Returns { action, steps? } or null when the key isn't ours.
     */
    function routeKey(key, ctx) {
        const k = key.key;
        if (!ctx || ctx.overlay || (!ctx.timeline && !ctx.rig)) return null;

        if (ctx.timeline && key.mod && !key.alt && lower(k) === 's') return { action: 'save' };

        // Undo / redo: ⌘/Ctrl Z, ⇧⌘/Ctrl Z, Ctrl Y. Not in a text field, which has its own.
        if (ctx.timeline && key.mod && !key.alt && !ctx.textEntry) {
            if (lower(k) === 'z') return { action: key.shift ? 'redo' : 'undo' };
            if (lower(k) === 'y' && !key.shift) return { action: 'redo' };
        }

        if (k === 'Escape') {
            if (ctx.menu) return { action: 'close-menu' };
            if (ctx.typing) return null;
            if (ctx.rig && ctx.fixture) return { action: 'rig-deselect' };
            if (ctx.timeline && ctx.selection) return { action: 'select-none' };
            if (ctx.timeline && ctx.section) return { action: 'clear-section' };
            if (ctx.rig) return { action: 'rig-close' };
            if (ctx.timeline) return { action: 'close-timeline' };
            return null;
        }

        if (ctx.typing || key.alt) return null;

        if (k === ' ' || k === 'Spacebar') {
            if (key.mod) return null;
            if (ctx.rig) return { action: 'rig-play-pause' };
            if (!ctx.timeline) return null;
            if (ctx.live) return { action: 'live-pause-resume' };
            return { action: 'rig-open-play' };
        }

        if (!ctx.timeline) return null;   // the rest edit the timeline

        if (key.mod) {
            const m = lower(k);
            if (m === 'd') return ctx.selection ? { action: 'duplicate' } : null;
            if (m === 'a') return { action: 'select-all' };
            return null;
        }

        switch (k) {
            case 'Delete':
            case 'Backspace':
                return ctx.selection ? { action: 'delete' } : null;
            case 'ArrowLeft':
            case 'ArrowRight': {
                const steps = (k === 'ArrowLeft' ? -1 : 1) * (key.shift ? 10 : 1);
                return { action: ctx.selection ? 'nudge-cues' : 'move-cursor', steps };
            }
            case '[': return { action: 'prev-cue' };
            case ']': return { action: 'next-cue' };
            case 'Home': return { action: 'cursor-start' };
            case 'End': return { action: 'cursor-end' };
            case '+':
            case '=': return { action: 'zoom-in' };
            case '-':
            case '_': return { action: 'zoom-out' };
            case '?': return { action: 'help' };
        }
        switch (lower(k)) {
            case 'f': return { action: 'zoom-fit' };
            case 'n': return { action: 'add-cue' };
            case 'm': return { action: 'add-marker' };
            case 'v': return { action: 'toggle-rig' };
            case 'p': return ctx.selection === 1 ? { action: 'preview-cue' } : null;
        }
        return null;
    }

    /**
     * The cue to step to from `fromMs`: dir -1 for the previous one, +1 for
     * the next. `times` are the cues' start times in ms, in any order.
     * Returns the index into `times`, or -1 when there's none that way.
     * A cue within 1 ms of `fromMs` counts as "here", so repeated presses move on.
     */
    function neighbourCue(times, fromMs, dir) {
        let best = -1;
        for (let i = 0; i < times.length; i++) {
            const t = times[i];
            if (dir < 0 ? t < fromMs - 1 : t > fromMs + 1) {
                if (best < 0 || (dir < 0 ? t > times[best] : t < times[best])) best = i;
            }
        }
        return best;
    }

    /** Cursor moved by `steps` snap steps, kept within [0, totalMs]. */
    function stepCursor(ms, steps, stepMs, totalMs) {
        const from = Number.isFinite(ms) ? ms : 0;
        const to = Math.round((from + steps * stepMs) / stepMs) * stepMs;
        return Math.max(0, Math.min(Number.isFinite(totalMs) ? totalMs : to, to));
    }

    /**
     * True when the focused element has its own text undo (text inputs,
     * textareas, contenteditable): ⌘Z there undoes the typing, not the timeline.
     * A select or checkbox has none, so ⌘Z after picking a scene undoes the pick.
     */
    function isTextEntry(el) {
        if (!el) return false;
        if (el.isContentEditable) return true;
        const tag = String(el.tagName || '').toUpperCase();
        if (tag === 'TEXTAREA') return true;
        if (tag === 'INPUT') {
            const type = String(el.type || 'text').toLowerCase();
            return !NON_TEXT_INPUTS.has(type) && type !== 'checkbox' && type !== 'radio';
        }
        return false;
    }

    function lower(k) { return typeof k === 'string' ? k.toLowerCase() : ''; }

    // For the hint line and the shortcuts list in the editor.
    const SHORTCUTS = [
        ['Space', 'Play or pause: the virtual rig and song, or the running cue list'],
        ['← →', 'Move the cursor one snap step (Shift: ×10); with cues selected, move them'],
        ['[ ]', 'Previous / next cue'],
        ['Home End', 'Cursor to the start / end'],
        ['N', 'New cue at the cursor'],
        ['M', 'Drop a rehearsal marker: at the playhead while the list runs, else at the cursor'],
        ['P', 'Preview the selected cue'],
        ['Delete', 'Delete the selected cues'],
        ['⌘/Ctrl D', 'Duplicate the selected cues'],
        ['⌘/Ctrl A', 'Select every cue'],
        ['⌘/Ctrl S', 'Save'],
        ['⌘/Ctrl Z', 'Undo the last change'],
        ['⇧⌘/Ctrl Z', 'Redo (Ctrl Y too)'],
        ['+ − F', 'Zoom in, out, fit'],
        ['V', 'Open or close the virtual rig'],
        ['Enter', 'Select the focused cue (Shift: add it to the selection)'],
        ['Esc', 'Close the menu, then clear the selection, then the song section, then close the virtual rig, then the timeline'],
        ['?', 'Show or hide this list'],
    ];

    return { isTypingTarget, isTextEntry, routeKey, neighbourCue, stepCursor, SHORTCUTS };
});
