// Tests for static/js/view_url.js. Run: node --test control-server/tests/js/*.test.js
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const VU = require(path.join(__dirname, '..', '..', 'static', 'js', 'view_url.js'));

const TABS = ['chat', 'ai', 'console', 'stage', 'cuelists', 'settings'];

test('parse keeps old ?tab= links working', () => {
    assert.deepEqual(VU.parse('?tab=settings', TABS), { tab: 'settings', sub: null, look: null });
    assert.deepEqual(VU.parse('', TABS), { tab: null, sub: null, look: null });
    assert.deepEqual(VU.parse('?tab=nope', TABS), { tab: null, sub: null, look: null });
    assert.deepEqual(VU.parse('tab=stage'), { tab: 'stage', sub: null, look: null });
});

test('parse reads an open timeline or cue stack', () => {
    assert.deepEqual(VU.parse('?tab=cuelists&timeline=12', TABS), { tab: 'cuelists', sub: { kind: 'timeline', id: 12 }, look: null });
    assert.deepEqual(VU.parse('?tab=cuelists&stack=3', TABS), { tab: 'cuelists', sub: { kind: 'stack', id: 3 }, look: null });
});

test('a sub-view without a tab implies its own tab', () => {
    assert.deepEqual(VU.parse('?stack=7', TABS), { tab: 'cuelists', sub: { kind: 'stack', id: 7 }, look: null });
    assert.deepEqual(VU.parse('?tab=bogus&timeline=2', TABS), { tab: 'cuelists', sub: { kind: 'timeline', id: 2 }, look: null });
});

test('a sub-view on another tab is ignored', () => {
    assert.deepEqual(VU.parse('?tab=settings&timeline=12', TABS), { tab: 'settings', sub: null, look: null });
});

test('bad ids are ignored', () => {
    for (const bad of ['0', '-1', 'abc', '1.5', '', '1e3', '12abc']) {
        assert.deepEqual(VU.parse(`?tab=cuelists&timeline=${bad}`, TABS), { tab: 'cuelists', sub: null, look: null }, bad);
    }
    assert.equal(VU.parseId(' 42 '), 42);
    assert.equal(VU.parseId(null), null);
});

test('timeline wins when both keys are present', () => {
    assert.deepEqual(VU.parse('?timeline=1&stack=2').sub, { kind: 'timeline', id: 1 });
});

test('build writes tab and sub-view, keeps other params', () => {
    assert.equal(VU.build('?tab=ai', { tab: 'cuelists', sub: { kind: 'timeline', id: 12 }, look: null }), '?tab=cuelists&timeline=12');
    assert.equal(VU.build('?debug=1&tab=cuelists&timeline=12', { tab: 'cuelists', sub: { kind: 'stack', id: 3 }, look: null }), '?debug=1&tab=cuelists&stack=3');
    assert.equal(VU.build('?tab=cuelists&stack=3', { tab: 'cuelists', sub: null, look: null }), '?tab=cuelists');
    assert.equal(VU.build('', {}), '');
});

test('build drops a sub-view that does not live on the tab', () => {
    assert.equal(VU.build('?tab=cuelists&timeline=12', { tab: 'settings', sub: { kind: 'timeline', id: 12 }, look: null }), '?tab=settings');
    assert.equal(VU.build('', { tab: 'cuelists', sub: { kind: 'nope', id: 1 }, look: null }), '?tab=cuelists');
    assert.equal(VU.build('', { tab: 'cuelists', sub: { kind: 'stack', id: 'x' } }), '?tab=cuelists');
});

test('build and parse round-trip', () => {
    const view = { tab: 'cuelists', sub: { kind: 'stack', id: 9 }, look: null };
    assert.deepEqual(VU.parse(VU.build('?x=y', view), TABS), view);
});

test('parse accepts a URLSearchParams', () => {
    assert.deepEqual(VU.parse(new URLSearchParams('tab=cuelists&stack=4'), TABS).sub, { kind: 'stack', id: 4 });
});

test('transition: what Back / Forward should do', () => {
    const t12 = { kind: 'timeline', id: 12 };
    const s3 = { kind: 'stack', id: 3 };
    assert.deepEqual(VU.transition(null, null), { close: false, open: null });
    assert.deepEqual(VU.transition(t12, { kind: 'timeline', id: '12' }), { close: false, open: null });
    assert.deepEqual(VU.transition(t12, null), { close: true, open: null });
    assert.deepEqual(VU.transition(null, s3), { close: false, open: s3 });
    assert.deepEqual(VU.transition(t12, s3), { close: true, open: s3 });
});

test('parse reads the look editor drawer, on any tab', () => {
    assert.deepEqual(VU.parse('?tab=cuelists&look=palette:SW%20Red', TABS).look, { kind: 'palette', name: 'SW Red' });
    assert.deepEqual(VU.parse('?tab=ai&look=scene%3ALights+ON', TABS).look, { kind: 'scene', name: 'Lights ON' });
    assert.deepEqual(VU.parse('?tab=cuelists&timeline=1&look=palette:A:B', TABS),
        { tab: 'cuelists', sub: { kind: 'timeline', id: 1 }, look: { kind: 'palette', name: 'A:B' } });
});

test('bad looks are ignored', () => {
    for (const bad of ['', 'palette', 'palette:', 'palette:  ', 'cue:X', ':X', 'scene:' + 'x'.repeat(201)]) {
        assert.equal(VU.parse('?look=' + encodeURIComponent(bad)).look, null, bad);
    }
});

test('build writes the look with readable spaces and keeps names exact', () => {
    assert.equal(VU.build('?tab=ai', { tab: 'ai', look: { kind: 'scene', name: 'Lights ON' } }), '?tab=ai&look=scene%3ALights%20ON');
    assert.equal(VU.build('?tab=ai&look=scene:X', { tab: 'ai', look: null }), '?tab=ai');
    const view = { tab: 'cuelists', sub: { kind: 'timeline', id: 4 }, look: { kind: 'palette', name: 'R&B + 50% / "hot"' } };
    assert.deepEqual(VU.parse(VU.build('', view), TABS), view);
    assert.equal(VU.build('', { tab: 'ai', look: { kind: 'nope', name: 'X' } }), '?tab=ai');
});

test('lookTransition: what Back / Forward should do with the drawer', () => {
    const red = { kind: 'palette', name: 'SW Red' };
    const on = { kind: 'scene', name: 'Lights ON' };
    assert.deepEqual(VU.lookTransition(null, null), { close: false, open: null });
    assert.deepEqual(VU.lookTransition(red, { kind: 'palette', name: 'SW Red' }), { close: false, open: null });
    assert.deepEqual(VU.lookTransition(red, null), { close: true, open: null });
    assert.deepEqual(VU.lookTransition(null, on), { close: false, open: on });
    assert.deepEqual(VU.lookTransition(red, on), { close: true, open: on });
});
