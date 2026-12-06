// Tests for static/js/swatch_picker.js. Run: node --test control-server/tests/js/*.test.js
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const SP = require(path.join(__dirname, '..', '..', 'static', 'js', 'swatch_picker.js'));

test('normHex: lower-cases six-digit hex, rejects the rest', () => {
    assert.equal(SP.normHex('#FF0080'), '#ff0080');
    assert.equal(SP.normHex(' #00ff00 '), '#00ff00');
    assert.equal(SP.normHex('#fff'), null);
    assert.equal(SP.normHex('red'), null);
    assert.equal(SP.normHex(null), null);
});

test('chips: one per fixture, in rig order, when they fit', () => {
    assert.deepEqual(SP.chips(['#0000ff', '#3c3c3b', '#0000FF', null, '#000000'], 6),
        { chips: ['#0000ff', '#3c3c3b', '#0000ff', 'off', 'off'], more: 0, fixtures: 5 });
});

test('chips: more fixtures than chips collapse to distinct colours, off last', () => {
    const c = SP.chips(['#ff0000', '#ff0000', null, '#0000ff', '#ff0000', '#000000', '#0000ff'], 4);
    assert.deepEqual(c, { chips: ['#ff0000', '#0000ff', 'off'], more: 0, fixtures: 7 });
});

test('chips: still too many colours: capped with a count of what was left out', () => {
    const c = SP.chips(['#000001', '#000002', '#000003', '#000004', '#000005'], 3);
    assert.deepEqual(c.chips, ['#000001', '#000002']);
    assert.equal(c.more, 3);
});

test('chips: nothing to show', () => {
    assert.deepEqual(SP.chips([], 4), { chips: [], more: 0, fixtures: 0 });
    assert.deepEqual(SP.chips(undefined, 4), { chips: [], more: 0, fixtures: 0 });
});

test('encode / decode round-trip, with "-" for no colour', () => {
    const attr = SP.encode(['#FF0000', null, 'junk', '#00ff00']);
    assert.equal(attr, '#ff0000 - - #00ff00');
    assert.deepEqual(SP.decode(attr), ['#ff0000', null, null, '#00ff00']);
    assert.deepEqual(SP.decode(''), []);
});

test('isDim: black, missing and very dark colours need an outline', () => {
    assert.equal(SP.isDim('#000000'), true);
    assert.equal(SP.isDim(null), true);
    assert.equal(SP.isDim('#0a0a0a'), true);
    assert.equal(SP.isDim('#ff0000'), false);
});

test('colorName: rough names for primaries, whites and dim colours', () => {
    assert.equal(SP.colorName('#ff0000'), 'red');
    assert.equal(SP.colorName('#00ff00'), 'green');
    assert.equal(SP.colorName('#0000ff'), 'blue');
    assert.equal(SP.colorName('#00ffff'), 'cyan');
    assert.equal(SP.colorName('#ff00ff'), 'magenta');
    assert.equal(SP.colorName('#ff8000'), 'orange');
    assert.equal(SP.colorName('#ffffff'), 'white');
    assert.equal(SP.colorName('#ffdcdc'), 'white');
    assert.equal(SP.colorName('#c8c8ff'), 'cool white');
    assert.equal(SP.colorName('#ffa757'), 'warm white');
    assert.equal(SP.colorName('#400000'), 'dim red');
    assert.equal(SP.colorName('#000000'), 'off');
    assert.equal(SP.colorName(null), 'off');
});

test('describe: fixture count and distinct colour names', () => {
    assert.equal(SP.describe(['#ff0000', '#ff0000', '#0000ff']), '3 fixtures: red, blue');
    assert.equal(SP.describe(['#ffffff']), '1 fixture: white');
    assert.equal(SP.describe([]), '');
    assert.equal(SP.describe(['#ff0000', null, '#0000ff', '#ff0000'], 'step'), '4 steps: red, off, blue');
});

test('moveIndex: arrows step, skipping disabled options and stopping at the ends', () => {
    const dis = [false, true, false, false];
    assert.equal(SP.moveIndex('ArrowDown', 0, 4, dis), 2);
    assert.equal(SP.moveIndex('ArrowUp', 2, 4, dis), 0);
    assert.equal(SP.moveIndex('ArrowDown', 3, 4, dis), 3);
    assert.equal(SP.moveIndex('ArrowUp', 0, 4, dis), 0);
});

test('moveIndex: Home / End / Page keys, and from nothing active', () => {
    const dis = [true, false, false, false, true];
    assert.equal(SP.moveIndex('Home', 3, 5, dis), 1);
    assert.equal(SP.moveIndex('End', 1, 5, dis), 3);
    assert.equal(SP.moveIndex('PageDown', 1, 5, dis, 10), 3);
    assert.equal(SP.moveIndex('PageUp', 3, 5, dis, 1), 2);
    assert.equal(SP.moveIndex('ArrowDown', -1, 5, dis), 1);
    assert.equal(SP.moveIndex('ArrowUp', null, 5, dis), 3);
});

test('moveIndex: other keys are not moves; empty lists stay put', () => {
    assert.equal(SP.moveIndex('Enter', 0, 3), null);
    assert.equal(SP.moveIndex('ArrowDown', 0, 0), null);
});

const NAMES = ['— pick a scene —', 'Blue wash', 'Blackout look', 'Red chase', 'Rose', 'blue hour'];

test('typeahead: a letter jumps to the next name starting with it, wrapping', () => {
    assert.equal(SP.typeahead(NAMES, 'r', 0), 3);
    assert.equal(SP.typeahead(NAMES, 'r', 3), 4);
    assert.equal(SP.typeahead(NAMES, 'r', 4), 3);
});

test('typeahead: repeating a letter cycles; a longer prefix narrows', () => {
    assert.equal(SP.typeahead(NAMES, 'bb', 1), 2);
    assert.equal(SP.typeahead(NAMES, 'blu', 1), 1);
    assert.equal(SP.typeahead(NAMES, 'blue h', 1), 5);
    assert.equal(SP.typeahead(NAMES, 'BLA', 0), 2);
});

test('typeahead: no match, empty input, disabled options', () => {
    assert.equal(SP.typeahead(NAMES, 'z', 0), -1);
    assert.equal(SP.typeahead(NAMES, '', 0), -1);
    assert.equal(SP.typeahead(NAMES, 'r', 0, [false, false, false, true, false, false]), 4);
});

test('liveColors: rgb as hex, colourless fixtures as grey at their level', () => {
    const live = SP.liveColors([
        { id: 0, rgb: [255, 0, 180], level: 255 },
        { id: 3, rgb: null, level: 128 },
        { id: 4, rgb: null, level: 0 },
        { id: 5, rgb: [300, -2, 16.4], level: 255 },
        { rgb: [1, 2, 3] },
    ]);
    assert.equal(live.get('0'), '#ff00b4');
    assert.equal(live.get('3'), '#808080');
    assert.equal(live.get('4'), '#000000');
    assert.equal(live.get('5'), '#ff0010');
    assert.equal(live.size, 4);
});

test('groupColors: one colour per fixture in group order, null when unknown', () => {
    const live = SP.liveColors([{ id: 1, rgb: [0, 0, 255] }, { id: 2, rgb: [255, 0, 0] }]);
    assert.deepEqual(SP.groupColors([2, '1', 9], live), ['#ff0000', '#0000ff', null]);
    assert.deepEqual(SP.groupColors(undefined, live), []);
    assert.equal(SP.chips(SP.groupColors([9], live)).chips[0], SP.OFF);
});

test('liveOptionColors: groups in stage order, "" is every fixture, fixtures get one chip', () => {
    const live = SP.liveColors([
        { id: 1, rgb: [255, 0, 0], level: 255 },
        { id: 2, rgb: null, level: 0 },
        { id: 3, rgb: [0, 0, 255], level: 255 },
    ]);
    const groups = [{ name: 'Pars', fixtures: [3, 1] }, { name: 'Ghost', fixtures: [9] }];
    const order = ['1', '3', '2'];
    // A group shows its fixtures left to right on the stage, not in stored order.
    assert.deepEqual(SP.liveOptionColors('group', 'Pars', live, groups, order), ['#ff0000', '#0000ff']);
    assert.deepEqual(SP.liveOptionColors('group', '', live, groups, order), ['#ff0000', '#0000ff', '#000000']);
    assert.deepEqual(SP.liveOptionColors('group', 'Ghost', live, groups, order), [null]);   // not on the rig: an off chip
    assert.deepEqual(SP.liveOptionColors('group', 'Missing', live, groups, order), []);
    assert.deepEqual(SP.liveOptionColors('fixture', '3', live), ['#0000ff']);
    assert.deepEqual(SP.liveOptionColors('fixture', '', live), []);                       // "+ Add a fixture"
    assert.deepEqual(SP.liveOptionColors('fixture', '9', live), []);
    assert.deepEqual(SP.liveOptionColors('group', 'Pars', null, groups, order), []);       // nothing fetched yet
    assert.deepEqual(SP.liveOptionColors('scene', 'Pars', live, groups, order), []);
});

test('syncPlan: recolours what the picker has, adds what is new, keeps the rest', () => {
    const options = [
        { value: '', label: '— pick a scene —' },
        { value: '3', label: 'Red' },
        { value: '7', label: 'Old name' },
        { value: '99', label: 'Missing: 99' },
    ];
    const items = [
        { value: '3', label: 'Red', colors: ['#ff0000'] },
        { value: '7', label: 'New name', colors: [null, '#0000ff'] },
        { value: '12', label: 'Saved from a phone', colors: ['#00ff00'] },
        { value: '12', label: 'duplicate', colors: [] },
    ];
    assert.deepEqual(SP.syncPlan(options, items, true), {
        update: [{ index: 1, colors: ['#ff0000'] }, { index: 2, colors: [null, '#0000ff'], label: 'New name' }],
        add: [{ value: '12', label: 'Saved from a phone', colors: ['#00ff00'] }],
    });
    // Keyed by name, a rename is a new item, not a relabel.
    const byName = SP.syncPlan([{ value: 'Red', label: 'Red' }], [{ value: 'Red', label: 'Red', colors: [] }]);
    assert.deepEqual(byName, { update: [{ index: 0, colors: [] }], add: [] });
    assert.deepEqual(SP.syncPlan(options, null), { update: [], add: [] });
});
