// Tests for static/js/stage_names.js. Run: node --test control-server/tests/js/*.test.js
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const SN = require(path.join(__dirname, '..', '..', 'static', 'js', 'stage_names.js'));

const fx = [0, 1, 2, 3].map(id => ({ id, name: `SlimPAR [${id}]` }));

test('displayName puts the stage label before the QLC+ name', () => {
    assert.equal(SN.displayName({ id: 8, name: 'SlimPAR Pro H USB [8]', stage_label: 'L1' }), 'L1 · SlimPAR Pro H USB [8]');
    assert.equal(SN.displayName({ id: 8, name: 'SlimPAR Pro H USB [8]', stage_label: '' }), 'SlimPAR Pro H USB [8]');
    assert.equal(SN.displayName({ id: 8 }), 'Fixture 8');
    assert.equal(SN.displayName(null), '');
});

test('displayName with a labels map uses only the map', () => {
    const f = { id: 2, name: 'Par', stage_label: 'old' };
    assert.equal(SN.displayName(f, { 2: 'Wash' }), 'Wash · Par');
    assert.equal(SN.displayName(f, {}), 'Par');
});

test('shortName is the label alone, or the QLC+ name', () => {
    assert.equal(SN.shortName({ id: 1, name: 'Par', stage_label: 'L3' }), 'L3');
    assert.equal(SN.shortName({ id: 1, name: 'Par', stage_label: '' }), 'Par');
    assert.equal(SN.shortName({ id: 1, name: 'Par', stage_label: 'L3' }, {}), 'Par');
    assert.equal(SN.shortName({ id: 2 }, { 2: 'Wash' }), 'Wash');
});

test('cleanLabel matches the server', () => {
    assert.equal(SN.cleanLabel('  Stage   left\twash '), 'Stage left wash');
    assert.equal(SN.cleanLabel(null), '');
    assert.equal(SN.cleanLabel('x'.repeat(40)).length, SN.LABEL_MAX);
});

test('sortIds puts known ids in stage order and keeps the rest after', () => {
    assert.deepEqual(SN.sortIds([0, 1, 2, 9], ['2', '0', '1']), [2, 0, 1, 9]);
    assert.deepEqual(SN.sortIds(['5', 4], []), ['5', 4]);
    assert.deepEqual(SN.sortIds(null, ['1']), []);
});

test('sortFixtures orders fixture objects', () => {
    assert.deepEqual(SN.sortFixtures(fx, ['3', '1']).map(f => f.id), [3, 1, 0, 2]);
});

test('orderIds goes left to right, ties front to back, unplaced after', () => {
    const pos = { 3: { x: 1, y: 2 }, 0: { x: 1, y: 1 }, 2: { x: 4, y: 0 } };
    assert.deepEqual(SN.orderIds(fx, pos), ['0', '3', '2', '1']);
    assert.deepEqual(SN.orderIds(fx, {}), ['0', '1', '2', '3']);
});

test('numberLeftToRight labels placed fixtures and keeps others', () => {
    // The bar on the Pi: ids 7, 5, 4, 1, 8, 3, 0, 6 from left to right.
    const bar = [7, 5, 4, 1, 8, 3, 0, 6];
    const rig = [0, 1, 3, 4, 5, 6, 7, 8].map(id => ({ id, name: `SlimPAR Pro H USB [${id}]` })).concat({ id: 9, name: 'Hazer' });
    const pos = Object.fromEntries(bar.map((id, i) => [id, { x: i + 0.5, y: 1 }]));
    const out = SN.numberLeftToRight(rig, pos, { 9: 'Haze', 7: 'old' });
    assert.deepEqual(bar.map(id => out[id]), ['L1', 'L2', 'L3', 'L4', 'L5', 'L6', 'L7', 'L8']);
    assert.equal(out[9], 'Haze');
    assert.deepEqual(SN.numberLeftToRight(fx, { 1: { x: 0, y: 0 } }, null, 'P'), { 1: 'P1' });
});
