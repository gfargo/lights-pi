// Tests for static/js/console_view.js. Run: node --test control-server/tests/js/*.test.js
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const CV = require(path.join(__dirname, '..', '..', 'static', 'js', 'console_view.js'));

const proH = { id: 1, universe: 0, address: 0, channel_info: [
    { offset: 0, role: 'dimmer' }, { offset: 1, role: 'red' }, { offset: 2, role: 'green' },
    { offset: 3, role: 'blue' }, { offset: 4, role: 'amber' }, { offset: 5, role: null }] };
const par56 = { id: 4, universe: 0, address: 7, channel_info: [
    { offset: 0, role: 'red' }, { offset: 1, role: 'green' }, { offset: 2, role: 'blue' }] };
const smoke = { id: 9, universe: 1, address: 0, channel_info: [{ offset: 0, role: 'fan' }] };

test('roleValues reads absolute 1-based channels', () => {
    const v = { 1: 128, 2: 255, 3: 0, 4: 10, 8: 50, 9: 60, 10: 70, 513: 200 };
    assert.deepEqual(CV.roleValues(proH, v), { dimmer: 128, red: 255, green: 0, blue: 10, amber: 0 });
    assert.deepEqual(CV.roleValues(par56, v), { red: 50, green: 60, blue: 70 });
    assert.deepEqual(CV.roleValues(smoke, v), { fan: 200 });
});

test('swatchRgb mixes colour and applies the dimmer', () => {
    assert.deepEqual(CV.swatchRgb({ dimmer: 255, red: 255 }), [255, 0, 0]);
    assert.deepEqual(CV.swatchRgb({ dimmer: 0, red: 255, blue: 255 }), [0, 0, 0]);
    assert.deepEqual(CV.swatchRgb({ red: 255, amber: 255 }), [255, 150, 0]);
    assert.equal(CV.swatchRgb({ dimmer: 200 }), null);
});

test('masterScope and hint say how the master reaches each fixture', () => {
    assert.deepEqual(CV.masterScope([proH, par56, smoke]), { dimmer: [1], colour: [4], none: [9] });
    assert.equal(CV.masterHint([proH, par56]),
        'Dims every light by the same amount: 1 fixture through the dimmer, 1 fixture through colour (no dimmer).');
    assert.equal(CV.masterHint([par56, smoke]),
        'Dims every light by the same amount: 1 fixture through colour (no dimmer). 1 fixture with no dimmer or colour isn’t affected.');
    assert.equal(CV.masterHint([]), 'No fixtures yet.');
});
