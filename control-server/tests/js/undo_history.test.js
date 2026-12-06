// Tests for static/js/undo_history.js. Run: node --test control-server/tests/js/*.test.js
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const { createHistory } = require(path.join(__dirname, '..', '..', 'static', 'js', 'undo_history.js'));

const snap = (cues, selected = []) => ({ cues: JSON.stringify(cues), selected });

test('a fresh history has nothing to undo or redo', () => {
    const h = createHistory();
    h.reset(snap([1]));
    assert.equal(h.canUndo(), false);
    assert.equal(h.canRedo(), false);
    assert.equal(h.undo(), null);
    assert.equal(h.redo(), null);
});

test('undo walks back through commits, redo walks forward', () => {
    const h = createHistory();
    const a = snap([1]), b = snap([1, 2]), c = snap([1, 2, 3]);
    h.reset(a);
    assert.equal(h.commit(b, null, 0), true);
    assert.equal(h.commit(c, null, 5000), true);
    assert.equal(h.undo(), b);
    assert.equal(h.undo(), a);
    assert.equal(h.undo(), null);
    assert.equal(h.canRedo(), true);
    assert.equal(h.redo(), b);
    assert.equal(h.redo(), c);
    assert.equal(h.redo(), null);
});

test('a new change after undo drops the redo branch', () => {
    const h = createHistory();
    h.reset(snap([1]));
    h.commit(snap([1, 2]), null, 0);
    h.undo();
    h.commit(snap([1, 9]), null, 10);
    assert.equal(h.canRedo(), false);
    assert.deepEqual(JSON.parse(h.undo().cues), [1]);
});

test('selection-only commits are not undo steps', () => {
    const h = createHistory();
    h.reset(snap([1], []));
    assert.equal(h.commit(snap([1], ['c1']), null, 0), false);
    assert.equal(h.canUndo(), false);
    // ...but the newest selection comes back with the next undo's redo.
    h.commit(snap([1, 2], ['c2']), null, 10);
    h.undo();
    assert.deepEqual(h.redo().selected, ['c2']);
});

test('same-tag commits close together make one step', () => {
    const h = createHistory({ coalesceMs: 1000 });
    h.reset(snap([0]));
    h.commit(snap([250]), 'nudge', 0);
    h.commit(snap([500]), 'nudge', 300);
    h.commit(snap([750]), 'nudge', 900);
    assert.deepEqual(h.sizes(), { undo: 1, redo: 0 });
    assert.deepEqual(JSON.parse(h.undo().cues), [0]);
});

test('a pause, a different tag or an untagged commit starts a new step', () => {
    const h = createHistory({ coalesceMs: 1000 });
    h.reset(snap([0]));
    h.commit(snap([1]), 'nudge', 0);
    h.commit(snap([2]), 'nudge', 2000);     // pause
    h.commit(snap([3]), 'drag', 2100);      // other tag
    h.commit(snap([4]), null, 2200);        // untagged
    h.commit(snap([5]), null, 2300);
    assert.equal(h.sizes().undo, 5);
});

test('undo breaks a run: the next same-tag commit is its own step', () => {
    const h = createHistory();
    h.reset(snap([0]));
    h.commit(snap([1]), 'nudge', 0);
    h.undo();
    h.commit(snap([2]), 'nudge', 100);
    assert.equal(h.sizes().undo, 1);
    assert.deepEqual(JSON.parse(h.undo().cues), [0]);
});

test('the undo stack is capped, dropping the oldest steps', () => {
    const h = createHistory({ limit: 3 });
    h.reset(snap([0]));
    for (let i = 1; i <= 5; i++) h.commit(snap([i]), null, i * 5000);
    assert.equal(h.sizes().undo, 3);
    assert.deepEqual(JSON.parse(h.undo().cues), [4]);
    assert.deepEqual(JSON.parse(h.undo().cues), [3]);
    assert.deepEqual(JSON.parse(h.undo().cues), [2]);
    assert.equal(h.undo(), null);
});

test('rebase swaps the baseline without a step', () => {
    const h = createHistory();
    h.reset(snap([1]));
    h.commit(snap([1, 2]), null, 0);
    h.rebase(snap([1, 2], ['saved']));
    assert.equal(h.sizes().undo, 1);
    h.undo();
    assert.deepEqual(h.redo().selected, ['saved']);
});

test('reset clears both stacks', () => {
    const h = createHistory();
    h.reset(snap([1]));
    h.commit(snap([2]), null, 0);
    h.undo();
    h.reset(snap([7]));
    assert.equal(h.canUndo(), false);
    assert.equal(h.canRedo(), false);
});
