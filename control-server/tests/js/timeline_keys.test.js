// Tests for static/js/timeline_keys.js. Run: node --test control-server/tests/js/*.test.js
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const TK = require(path.join(__dirname, '..', '..', 'static', 'js', 'timeline_keys.js'));

const key = (k, mods = {}) => ({ key: k, shift: false, mod: false, alt: false, ...mods });
const tlCtx = (extra = {}) => ({ timeline: true, rig: false, typing: false, overlay: false, menu: false,
    selection: 0, live: null, fixture: false, ...extra });
const action = (k, ctx) => { const r = TK.routeKey(k, ctx); return r && r.action; };

test('isTypingTarget: text fields, selects and contenteditable keep their keys', () => {
    assert.equal(TK.isTypingTarget({ tagName: 'INPUT', type: 'text' }), true);
    assert.equal(TK.isTypingTarget({ tagName: 'input' }), true);              // no type → text
    assert.equal(TK.isTypingTarget({ tagName: 'INPUT', type: 'number' }), true);
    assert.equal(TK.isTypingTarget({ tagName: 'INPUT', type: 'checkbox' }), true);
    assert.equal(TK.isTypingTarget({ tagName: 'TEXTAREA' }), true);
    assert.equal(TK.isTypingTarget({ tagName: 'SELECT' }), true);
    assert.equal(TK.isTypingTarget({ tagName: 'DIV', isContentEditable: true }), true);
});

test('isTypingTarget: custom dropdowns (combobox / listbox) keep their keys', () => {
    assert.equal(TK.isTypingTarget({ tagName: 'BUTTON', getAttribute: n => (n === 'role' ? 'combobox' : null) }), true);
    assert.equal(TK.isTypingTarget({ tagName: 'DIV', role: 'listbox' }), true);
    assert.equal(TK.isTypingTarget({ tagName: 'BUTTON', getAttribute: () => null }), false);
});

test('isTypingTarget: buttons, sliders and the page are not typing', () => {
    assert.equal(TK.isTypingTarget(null), false);
    assert.equal(TK.isTypingTarget({ tagName: 'BODY' }), false);
    assert.equal(TK.isTypingTarget({ tagName: 'BUTTON' }), false);
    assert.equal(TK.isTypingTarget({ tagName: 'INPUT', type: 'range' }), false);
    assert.equal(TK.isTypingTarget({ tagName: 'INPUT', type: 'button' }), false);
});

test('nothing open: no key is ours', () => {
    const ctx = tlCtx({ timeline: false });
    for (const k of [' ', 'Escape', 'ArrowLeft', 'n', 'Delete']) assert.equal(TK.routeKey(key(k), ctx), null, k);
    assert.equal(TK.routeKey(key('s', { mod: true }), ctx), null);
});

test('an overlay (modal, sheet) takes every key', () => {
    const ctx = tlCtx({ overlay: true, rig: true });
    for (const k of [' ', 'Escape', 'ArrowRight']) assert.equal(TK.routeKey(key(k), ctx), null, k);
});

test('Space: rig open plays/pauses the drawer, whatever the timeline does', () => {
    assert.equal(action(key(' '), tlCtx({ rig: true })), 'rig-play-pause');
    assert.equal(action(key(' '), tlCtx({ rig: true, live: 'running' })), 'rig-play-pause');
    // The drawer can be open from a cue stack, without a timeline.
    assert.equal(action(key(' '), tlCtx({ timeline: false, rig: true })), 'rig-play-pause');
});

test('Space: timeline only pauses a live run, never starts one', () => {
    assert.equal(action(key(' '), tlCtx({ live: 'running' })), 'live-pause-resume');
    assert.equal(action(key(' '), tlCtx({ live: 'paused' })), 'live-pause-resume');
    assert.equal(action(key(' '), tlCtx()), 'rig-open-play');
});

test('Space is left alone while typing, with a modifier, or with Alt', () => {
    assert.equal(TK.routeKey(key(' '), tlCtx({ typing: true })), null);
    assert.equal(TK.routeKey(key(' ', { mod: true }), tlCtx()), null);
    assert.equal(TK.routeKey(key(' ', { alt: true }), tlCtx()), null);
});

test('Escape peels one layer at a time', () => {
    assert.equal(action(key('Escape'), tlCtx({ menu: true, selection: 2, rig: true })), 'close-menu');
    assert.equal(action(key('Escape'), tlCtx({ rig: true, fixture: true, selection: 2 })), 'rig-deselect');
    assert.equal(action(key('Escape'), tlCtx({ rig: true, selection: 2 })), 'select-none');
    assert.equal(action(key('Escape'), tlCtx({ section: true })), 'clear-section');
    assert.equal(action(key('Escape'), tlCtx({ section: true, selection: 1 })), 'select-none');
    assert.equal(action(key('Escape'), tlCtx({ rig: true, section: true })), 'clear-section');
    assert.equal(action(key('Escape'), tlCtx({ rig: true })), 'rig-close');
    assert.equal(action(key('Escape'), tlCtx()), 'close-timeline');
    // In a text field Escape only closes the menu.
    assert.equal(action(key('Escape'), tlCtx({ typing: true, menu: true })), 'close-menu');
    assert.equal(TK.routeKey(key('Escape'), tlCtx({ typing: true, selection: 1 })), null);
});

test('Save works even from a text field', () => {
    assert.equal(action(key('s', { mod: true }), tlCtx({ typing: true })), 'save');
    assert.equal(action(key('S', { mod: true, shift: true }), tlCtx()), 'save');
    assert.equal(TK.routeKey(key('s'), tlCtx()), null);
});

test('Arrows move the cursor, or the selected cues', () => {
    assert.deepEqual(TK.routeKey(key('ArrowRight'), tlCtx()), { action: 'move-cursor', steps: 1 });
    assert.deepEqual(TK.routeKey(key('ArrowLeft', { shift: true }), tlCtx()), { action: 'move-cursor', steps: -10 });
    assert.deepEqual(TK.routeKey(key('ArrowLeft'), tlCtx({ selection: 1 })), { action: 'nudge-cues', steps: -1 });
    assert.equal(TK.routeKey(key('ArrowRight'), tlCtx({ typing: true })), null);
});

test('editing keys need the timeline and, where it matters, a selection', () => {
    assert.equal(TK.routeKey(key('Delete'), tlCtx()), null);
    assert.equal(action(key('Backspace'), tlCtx({ selection: 1 })), 'delete');
    assert.equal(TK.routeKey(key('d', { mod: true }), tlCtx()), null);
    assert.equal(action(key('d', { mod: true }), tlCtx({ selection: 3 })), 'duplicate');
    assert.equal(action(key('a', { mod: true }), tlCtx()), 'select-all');
    assert.equal(action(key('N'), tlCtx()), 'add-cue');
    assert.equal(action(key('m'), tlCtx()), 'add-marker');
    assert.equal(action(key('M'), tlCtx({ live: 'running' })), 'add-marker');
    assert.equal(TK.routeKey(key('m'), tlCtx({ typing: true })), null);
    assert.equal(action(key('p'), tlCtx({ selection: 1 })), 'preview-cue');
    assert.equal(TK.routeKey(key('p'), tlCtx({ selection: 2 })), null);
    assert.equal(action(key('['), tlCtx()), 'prev-cue');
    assert.equal(action(key(']'), tlCtx()), 'next-cue');
    assert.equal(action(key('Home'), tlCtx()), 'cursor-start');
    assert.equal(action(key('End'), tlCtx()), 'cursor-end');
    assert.equal(action(key('='), tlCtx()), 'zoom-in');
    assert.equal(action(key('-'), tlCtx()), 'zoom-out');
    assert.equal(action(key('f'), tlCtx()), 'zoom-fit');
    assert.equal(action(key('v'), tlCtx()), 'toggle-rig');
    assert.equal(action(key('?'), tlCtx()), 'help');
    // With only the rig open (a cue stack's preview) they do nothing.
    assert.equal(TK.routeKey(key('n'), tlCtx({ timeline: false, rig: true })), null);
    assert.equal(TK.routeKey(key('m'), tlCtx({ timeline: false, rig: true })), null);
    assert.equal(TK.routeKey(key('Delete'), tlCtx({ timeline: false, rig: true, selection: 1 })), null);
});

test('neighbourCue steps past the cue under the cursor', () => {
    const times = [5000, 0, 2000, 9000];   // unsorted on purpose
    assert.equal(TK.neighbourCue(times, 0, 1), 2);       // 2000
    assert.equal(TK.neighbourCue(times, 2000, 1), 0);    // 5000, not 2000 again
    assert.equal(TK.neighbourCue(times, 2000.5, 1), 0);
    assert.equal(TK.neighbourCue(times, 9000, 1), -1);
    assert.equal(TK.neighbourCue(times, 6000, -1), 0);   // 5000
    assert.equal(TK.neighbourCue(times, 5000, -1), 2);   // 2000
    assert.equal(TK.neighbourCue(times, 0, -1), -1);
    assert.equal(TK.neighbourCue([], 100, 1), -1);
});

test('stepCursor snaps to the grid and stays in range', () => {
    assert.equal(TK.stepCursor(0, 1, 250, 10000), 250);
    assert.equal(TK.stepCursor(1000, -10, 250, 10000), 0);
    assert.equal(TK.stepCursor(9900, 10, 250, 10000), 10000);
    assert.equal(TK.stepCursor(null, 2, 100, 10000), 200);
    assert.equal(TK.stepCursor(130, 1, 100, 10000), 200);   // lands back on the grid
});

test('SHORTCUTS lists Space first', () => {
    assert.equal(TK.SHORTCUTS[0][0], 'Space');
    for (const [k, what] of TK.SHORTCUTS) { assert.ok(k && what); }
});

test('isTextEntry: only fields with their own text undo', () => {
    assert.equal(TK.isTextEntry({ tagName: 'INPUT', type: 'text' }), true);
    assert.equal(TK.isTextEntry({ tagName: 'TEXTAREA' }), true);
    assert.equal(TK.isTextEntry({ tagName: 'DIV', isContentEditable: true }), true);
    assert.equal(TK.isTextEntry({ tagName: 'SELECT' }), false);
    assert.equal(TK.isTextEntry({ tagName: 'INPUT', type: 'checkbox' }), false);
    assert.equal(TK.isTextEntry({ tagName: 'BUTTON' }), false);
    assert.equal(TK.isTextEntry(null), false);
});

test('undo and redo', () => {
    assert.equal(action(key('z', { mod: true }), tlCtx()), 'undo');
    assert.equal(action(key('Z', { mod: true, shift: true }), tlCtx()), 'redo');
    assert.equal(action(key('y', { mod: true }), tlCtx()), 'redo');
    // From a select (typing, but no text undo of its own) they still work.
    assert.equal(action(key('z', { mod: true }), tlCtx({ typing: true, textEntry: false })), 'undo');
    // In a text field ⌘Z is the field's.
    assert.equal(TK.routeKey(key('z', { mod: true }), tlCtx({ typing: true, textEntry: true })), null);
    assert.equal(TK.routeKey(key('z'), tlCtx()), null);
    assert.equal(TK.routeKey(key('z', { mod: true, alt: true }), tlCtx()), null);
    // Only with the timeline open.
    assert.equal(TK.routeKey(key('z', { mod: true }), tlCtx({ timeline: false, rig: true })), null);
});
