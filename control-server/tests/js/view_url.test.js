// Tests for static/js/view_url.js. Run: node --test control-server/tests/js/*.test.js
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const VU = require(path.join(__dirname, '..', '..', 'static', 'js', 'view_url.js'));

const TABS = ['chat', 'ai', 'console', 'stage', 'cuelists', 'settings'];

test('parse keeps old ?tab= links working', () => {
    assert.deepEqual(VU.parse('?tab=settings', TABS), { tab: 'settings', sub: null });
    assert.deepEqual(VU.parse('', TABS), { tab: null, sub: null });
    assert.deepEqual(VU.parse('?tab=nope', TABS), { tab: null, sub: null });
    assert.deepEqual(VU.parse('tab=stage'), { tab: 'stage', sub: null });
});

test('parse reads an open timeline or cue stack', () => {
    assert.deepEqual(VU.parse('?tab=cuelists&timeline=12', TABS), { tab: 'cuelists', sub: { kind: 'timeline', id: 12 } });
    assert.deepEqual(VU.parse('?tab=cuelists&stack=3', TABS), { tab: 'cuelists', sub: { kind: 'stack', id: 3 } });
});

test('a sub-view without a tab implies its own tab', () => {
    assert.deepEqual(VU.parse('?stack=7', TABS), { tab: 'cuelists', sub: { kind: 'stack', id: 7 } });
    assert.deepEqual(VU.parse('?tab=bogus&timeline=2', TABS), { tab: 'cuelists', sub: { kind: 'timeline', id: 2 } });
});

test('a sub-view on another tab is ignored', () => {
    assert.deepEqual(VU.parse('?tab=settings&timeline=12', TABS), { tab: 'settings', sub: null });
});

test('bad ids are ignored', () => {
    for (const bad of ['0', '-1', 'abc', '1.5', '', '1e3', '12abc']) {
        assert.deepEqual(VU.parse(`?tab=cuelists&timeline=${bad}`, TABS), { tab: 'cuelists', sub: null }, bad);
    }
    assert.equal(VU.parseId(' 42 '), 42);
    assert.equal(VU.parseId(null), null);
});

test('timeline wins when both keys are present', () => {
    assert.deepEqual(VU.parse('?timeline=1&stack=2').sub, { kind: 'timeline', id: 1 });
});

test('build writes tab and sub-view, keeps other params', () => {
    assert.equal(VU.build('?tab=ai', { tab: 'cuelists', sub: { kind: 'timeline', id: 12 } }), '?tab=cuelists&timeline=12');
    assert.equal(VU.build('?debug=1&tab=cuelists&timeline=12', { tab: 'cuelists', sub: { kind: 'stack', id: 3 } }), '?debug=1&tab=cuelists&stack=3');
    assert.equal(VU.build('?tab=cuelists&stack=3', { tab: 'cuelists', sub: null }), '?tab=cuelists');
    assert.equal(VU.build('', {}), '');
});

test('build drops a sub-view that does not live on the tab', () => {
    assert.equal(VU.build('?tab=cuelists&timeline=12', { tab: 'settings', sub: { kind: 'timeline', id: 12 } }), '?tab=settings');
    assert.equal(VU.build('', { tab: 'cuelists', sub: { kind: 'nope', id: 1 } }), '?tab=cuelists');
    assert.equal(VU.build('', { tab: 'cuelists', sub: { kind: 'stack', id: 'x' } }), '?tab=cuelists');
});

test('build and parse round-trip', () => {
    const view = { tab: 'cuelists', sub: { kind: 'stack', id: 9 } };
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
