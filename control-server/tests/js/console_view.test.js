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

test('roleValues keeps the highest value of a role on several channels', () => {
    const twoDimmers = { universe: 0, address: 0, channel_info: [{ offset: 0, role: 'dimmer' }, { offset: 1, role: 'dimmer' }] };
    assert.deepEqual(CV.roleValues(twoDimmers, { 1: 40, 2: 200 }), { dimmer: 200 });
    assert.deepEqual(CV.roleValues(twoDimmers, {}), { dimmer: 0 });
});

// Same cases as tests/test_live_colour_parity.py checks against the server.
const SHARED = require(path.join(__dirname, '..', 'fixtures', 'live_colour_cases.json')).cases;
for (const c of SHARED) {
    test(`liveRgb matches the server: ${c.name}`, () => {
        assert.deepEqual(CV.liveRgb(c.roles), c.rgb);
    });
}

test('liveRgb mixes colour and applies the dimmer', () => {
    assert.deepEqual(CV.liveRgb({ dimmer: 255, red: 255 }), [255, 0, 0]);
    assert.deepEqual(CV.liveRgb({ dimmer: 0, red: 255, blue: 255 }), [0, 0, 0]);
    assert.deepEqual(CV.liveRgb({ red: 255, amber: 255 }), [255, 191, 0]);
    assert.deepEqual(CV.liveRgb({ dimmer: 200 }), [200, 200, 200]);
    assert.equal(CV.liveRgb({ fan: 200 }), null);
    assert.equal(CV.liveRgb({}), null);
    assert.deepEqual(CV.swatchRgb({ uv: 255 }), [110, 0, 200]);
});

test('cctToRgb matches known Kelvin points', () => {
    assert.deepEqual(CV.cctToRgb(6600), [255, 255, 255]);
    assert.deepEqual(CV.cctToRgb(1000), [255, 68, 0]);
    assert.equal(CV.cctToRgb(2700)[0], 255);
});

test('cardTint: off is null, hue at full strength, opacity from brightness', () => {
    assert.equal(CV.cardTint(null), null);
    assert.equal(CV.cardTint([0, 0, 0]), null);
    assert.equal(CV.cardTint([9, 9, 9]), null);           // below the Stage tab's lit threshold
    const dim = CV.cardTint([0, 0, 21]);
    assert.deepEqual(dim.hue, [0, 0, 255]);
    const full = CV.cardTint([255, 0, 180]);
    assert.deepEqual(full.hue, [255, 0, 180]);
    assert.equal(full.level, 1);
    assert.equal(full.alpha, CV.TINT_MAX);
    assert.ok(dim.alpha < full.alpha && dim.alpha > 0);
    assert.deepEqual(CV.cardTint([128, 64, 0]).hue, [255, 128, 0]);
});

test('cardTint follows the grand master', () => {
    assert.deepEqual(CV.cardTint([255, 0, 0], 128).rgb, [128, 0, 0]);
    assert.ok(CV.cardTint([255, 0, 0], 128).alpha < CV.cardTint([255, 0, 0], 255).alpha);
    assert.equal(CV.cardTint([255, 255, 255], 0), null);
    assert.equal(CV.cardTint([255, 0, 0], 'x').alpha, CV.TINT_MAX);   // unknown master: full
});

test('text stays readable over the strongest tint of any colour', () => {
    const card = [15, 15, 15];                       // --ink-1
    const paper = [241, 241, 238];                   // --paper
    const hues = [[255, 255, 255], [255, 255, 0], [0, 255, 255], [0, 255, 0], [255, 0, 0],
        [0, 0, 255], [255, 0, 255], [110, 0, 200], [255, 191, 0], [255, 220, 191]];
    for (const h of hues) {
        const t = CV.cardTint(h);
        const bg = CV.over(t.hue, t.alpha, card);
        const label = CV.over(paper, 0.82, bg);      // --paper-80, the channel labels
        const meta = CV.over(paper, 0.64, bg);       // --paper-60
        assert.ok(CV.contrast(paper, bg) >= 7, `paper on ${h}: ${CV.contrast(paper, bg)}`);
        assert.ok(CV.contrast(label, bg) >= 4.5, `paper-80 on ${h}: ${CV.contrast(label, bg)}`);
        assert.ok(CV.contrast(meta, bg) >= 4.5, `paper-60 on ${h}: ${CV.contrast(meta, bg)}`);
    }
});

test('masterScope and hint say how the master reaches each fixture', () => {
    assert.deepEqual(CV.masterScope([proH, par56, smoke]), { dimmer: [1], colour: [4], none: [9] });
    assert.equal(CV.masterHint([proH, par56]),
        'Dims every light by the same amount: 1 fixture through the dimmer, 1 fixture through colour (no dimmer).');
    assert.equal(CV.masterHint([par56, smoke]),
        'Dims every light by the same amount: 1 fixture through colour (no dimmer). 1 fixture with no dimmer or colour isn’t affected.');
    assert.equal(CV.masterHint([]), 'No fixtures yet.');
});

test('poll pace: fast while values move, slow once they settle', () => {
    assert.equal(CV.nextPollMs(0), CV.POLL_FAST_MS);
    assert.equal(CV.nextPollMs(CV.POLL_SETTLE - 1), CV.POLL_FAST_MS);
    assert.equal(CV.nextPollMs(CV.POLL_SETTLE), CV.POLL_SLOW_MS);
    assert.ok(CV.POLL_FAST_MS < CV.POLL_SLOW_MS);
});

test('valuesChanged compares reads, missing counts as 0', () => {
    assert.equal(CV.valuesChanged({ 1: 10, 2: 0 }, { 1: 10 }), false);
    assert.equal(CV.valuesChanged({ 1: 10 }, { 1: 11 }), true);
    assert.equal(CV.valuesChanged({}, { 3: 5 }), true);
    assert.equal(CV.valuesChanged({ 1: '7' }, { 1: 7 }), false);
    assert.equal(CV.valuesChanged(null, {}), false);
});
