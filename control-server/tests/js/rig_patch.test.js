// Tests for static/js/rig_patch.js. Run: node --test control-server/tests/js/*.test.js
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const RP = require(path.join(__dirname, '..', '..', 'static', 'js', 'rig_patch.js'));

const rig = [
    { id: 2, name: 'Dim', universe: 1, address: 0, channels: 1 },
    { id: 1, name: 'Wash', universe: 0, address: 9, channels: 3 },
];

test('label says the maker once', () => {
    assert.equal(RP.label('Generic', 'Generic RGB'), 'Generic RGB');
    assert.equal(RP.label('Chauvet', 'SlimPAR 56'), 'Chauvet SlimPAR 56');
    assert.equal(RP.label('', 'Par'), 'Par');
    assert.equal(RP.label(null, undefined), '');
});

test('addresses count from one on screen', () => {
    assert.equal(RP.rangeText(0, 7), '1–7');
    assert.equal(RP.rangeText(12, 1), '13');
    assert.equal(RP.where(rig[1]), 'Universe 1 · 10–12');
    assert.equal(RP.where(rig[0]), 'Universe 2 · 1');
});

test('sorted goes by universe then address and leaves the list alone', () => {
    assert.deepEqual(RP.sorted(rig).map(f => f.id), [1, 2]);
    assert.deepEqual(rig.map(f => f.id), [2, 1]);
    assert.deepEqual(RP.sorted(null), []);
});

test('nextFree fits round what is patched', () => {
    assert.equal(RP.nextFree(rig, 0, 3, 1), 1);
    assert.equal(RP.nextFree(rig, 0, 9, 1), 1);
    assert.equal(RP.nextFree(rig, 0, 10, 1), 13);
    assert.equal(RP.nextFree(rig, 0, 3, 4), 13);
    assert.equal(RP.nextFree(rig, 1, 1, 1), 2);
    assert.equal(RP.nextFree(rig, 2, 512, 1), 1);
    assert.equal(RP.nextFree(rig, 0, 600, 1), null);
    assert.equal(RP.nextFree([], 0, 0, 0), 1);
});

test('addedText says what went where', () => {
    assert.equal(RP.addedText([{ name: 'Par', universe: 0, address: 0, channels: 3 }]), 'Added Par at 1–3, universe 1.');
    assert.equal(RP.addedText([{ name: 'A', universe: 1, address: 0, channels: 7 }, { name: 'B', universe: 1, address: 7, channels: 7 }]),
        'Added 2 fixtures at 1–14, universe 2.');
    assert.equal(RP.addedText([]), 'Nothing was added.');
});

test('removedText says what went with the fixture', () => {
    assert.equal(RP.removedText('Wash', { scenes: 0, effects: 0, groups: 0, channel_groups: 0, sliders: 0 }), 'Removed Wash.');
    assert.equal(RP.removedText('Wash', { scenes: 2, groups: 1, channel_groups: 1, effects: 1, sliders: 0 }),
        'Removed Wash, and its levels in 2 scenes and its place in 1 effect, 2 groups.');
    assert.equal(RP.removedText('Wash', { scenes: 1 }), 'Removed Wash, and its levels in 1 scene.');
    assert.equal(RP.removedText('Wash'), 'Removed Wash.');
});
