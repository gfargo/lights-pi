'use strict';
// static/js/fixture_model.js: the fixture editor's changes to a profile.
const test = require('node:test');
const assert = require('node:assert');
const M = require('../../static/js/fixture_model.js');

function profile() {
    const p = M.blankProfile();
    p.channels = [];
    ['Red', 'Green', 'Blue', 'Mode'].forEach(n => M.addChannel(p, n));
    p.modes = [{
        name: '4ch', physical: null, heads: [[0, 1], [2]],
        channels: [
            { name: 'Red', acts_on: null }, { name: 'Green', acts_on: null },
            { name: 'Blue', acts_on: null }, { name: 'Mode', acts_on: 2 },
        ],
    }];
    p.channels[3].capabilities = [{ ...M.newCapability(0, 9), aliases: [{ mode: '4ch', channel: 'Red', with: 'Green' }] }];
    return p;
}
const names = mode => mode.channels.map(c => c.name);

test('names are made unique', () => {
    assert.strictEqual(M.uniqueName('Channel', []), 'Channel');
    assert.strictEqual(M.uniqueName('Channel', ['Channel', 'Channel 2']), 'Channel 3');
});

test('a blank profile has one channel in one mode', () => {
    const p = M.blankProfile();
    assert.deepStrictEqual(names(p.modes[0]), [p.channels[0].name]);
});

test('renaming a channel follows it into modes and aliases', () => {
    const p = profile();
    assert.strictEqual(M.renameChannel(p, 0, 'Amber'), true);
    assert.deepStrictEqual(names(p.modes[0]), ['Amber', 'Green', 'Blue', 'Mode']);
    assert.strictEqual(p.channels[3].capabilities[0].aliases[0].channel, 'Amber');
});

test('a rename onto another channel is refused', () => {
    const p = profile();
    assert.strictEqual(M.renameChannel(p, 0, 'Green'), false);
    assert.strictEqual(p.channels[0].name, 'Red');
});

test('moving a channel takes its head and ActsOn with it', () => {
    const p = profile();
    assert.strictEqual(M.moveInMode(p.modes[0], 2, -2), true);
    assert.deepStrictEqual(names(p.modes[0]), ['Blue', 'Red', 'Green', 'Mode']);
    assert.deepStrictEqual(p.modes[0].heads, [[1, 2], [0]]);
    assert.strictEqual(p.modes[0].channels[3].acts_on, 0);
});

test('a move off either end does nothing', () => {
    const p = profile();
    assert.strictEqual(M.moveInMode(p.modes[0], 0, -1), false);
    assert.strictEqual(M.moveInMode(p.modes[0], 3, 1), false);
    assert.deepStrictEqual(names(p.modes[0]), ['Red', 'Green', 'Blue', 'Mode']);
});

test('removing a channel renumbers what pointed past it', () => {
    const p = profile();
    M.removeChannel(p, 2);
    assert.deepStrictEqual(names(p.modes[0]), ['Red', 'Green', 'Mode']);
    assert.deepStrictEqual(p.modes[0].heads, [[0, 1]]);          // the emptied head goes
    assert.strictEqual(p.modes[0].channels[2].acts_on, null);    // its target is gone
});

test('removing a channel drops aliases that name it', () => {
    const p = profile();
    M.removeChannel(p, 1);
    assert.deepStrictEqual(p.channels[2].capabilities[0].aliases, []);
});

test('removing one of two same-named channels keeps the mode entry', () => {
    const p = profile();
    p.channels.push({ ...p.channels[0] });
    M.removeChannel(p, 4);
    assert.deepStrictEqual(names(p.modes[0]), ['Red', 'Green', 'Blue', 'Mode']);
});

test('a channel goes in a mode once', () => {
    const p = profile();
    assert.strictEqual(M.addToMode(p.modes[0], 'Red'), false);
    const mode = M.addMode(p);
    assert.strictEqual(M.addToMode(mode, 'Red'), true);
});

test('modes can be copied, renamed and removed', () => {
    const p = profile();
    const copy = M.addMode(p, 0);
    assert.strictEqual(copy.name, '4ch copy');
    copy.channels.pop();
    assert.strictEqual(p.modes[0].channels.length, 4);
    assert.strictEqual(M.renameMode(p, 1, '4ch'), false);
    M.renameMode(p, 0, 'Full');
    assert.strictEqual(p.channels[3].capabilities[0].aliases[0].mode, 'Full');
    M.removeMode(p, 0);
    assert.deepStrictEqual(p.channels[3].capabilities[0].aliases, []);
});

test('the next range is the first gap', () => {
    const r = (min, max) => ({ min, max });
    assert.deepStrictEqual(M.nextRange([]), r(0, 255));
    assert.deepStrictEqual(M.nextRange([r(0, 15)]), r(16, 255));
    assert.deepStrictEqual(M.nextRange([r(200, 255), r(0, 15)]), r(16, 199));
    assert.deepStrictEqual(M.nextRange([r(10, 255)]), r(0, 9));
    assert.strictEqual(M.nextRange([r(0, 255)]), null);
});

test('finds the range a level falls in', () => {
    const ch = { capabilities: [M.newCapability(0, 15), { ...M.newCapability(16, 255), name: 'Strobe' }] };
    assert.strictEqual(M.capabilityAt(ch, 16).name, 'Strobe');
    assert.strictEqual(M.capabilityAt({ capabilities: [] }, 0), null);
    assert.strictEqual(M.capabilityAt(undefined, 0), null);
});

test('a preset replaces group, colour and ranges', () => {
    const p = profile();
    const ch = p.channels[3];
    M.setPreset(ch, 'IntensityRed');
    assert.deepStrictEqual([ch.group, ch.colour, ch.capabilities], [null, null, []]);
    M.setPreset(ch, '');
    assert.deepStrictEqual([ch.preset, ch.group], [null, 'Intensity']);
});
