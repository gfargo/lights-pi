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

// The server's options.resources (qxf.RESOURCES), in part.
const RESOURCES = {
    ColorMacro: { kind: 'color', units: null }, ColorDoubleMacro: { kind: 'colors', units: null },
    GoboMacro: { kind: 'picture', units: null }, GoboShakeMacro: { kind: 'picture', units: null },
    StrobeFrequency: { kind: 'value', units: 'Hz' }, StrobeFreqRange: { kind: 'range', units: 'Hz' },
    PrismEffectOn: { kind: 'value', units: 'Faces' },
};
// The server's options.colour_names (qxf.QT_COLOUR_NAMES), in part.
const NAMES = { red: '#ff0000', lightblue: '#add8e6', transparent: '#000000' };
const resources = cap => [cap.preset, cap.res1, cap.res2];

test('colours are #rrggbb', () => {
    assert.ok(M.isColour('#ff8800') && M.isColour('#FF8800'));
    ['#f80', 'ff8800', 'red', '#ff880', null].forEach(c => assert.ok(!M.isColour(c), c));
});

test('colours read as Qt reads them, and come out as QLC+ saves them', () => {
    const cases = [
        ['#ff8800', '#ff8800'], ['#FF8800', '#ff8800'], ['#f80', '#ff8800'], ['#80ff8800', '#ff8800'],
        ['#fff000fff', '#ff00ff'], ['#ffff00008000', '#ff0080'], ['#123456789', '#124578'],
        ['red', '#ff0000'], ['Light Blue', '#add8e6'], ['transparent', '#000000'],
        ['', null], ['bogus', null], ['#12345', null], ['#ggg', null], ['ff8800', null], [null, null],
    ];
    cases.forEach(([value, saved]) => assert.strictEqual(M.canonicalColour(value, NAMES), saved, value));
});

test('a colour written another way keeps its colour through a preset change', () => {
    const cap = { ...M.newCapability(0, 9), preset: 'ColorMacro', res1: 'red' };
    M.setCapabilityPreset(cap, 'ColorDoubleMacro', RESOURCES, NAMES);
    assert.deepStrictEqual(resources(cap), ['ColorDoubleMacro', '#ff0000', '#ff0000']);
    const legacy = { ...M.newCapability(0, 9), color: '#f80' };
    M.setCapabilityPreset(legacy, 'ColorMacro', RESOURCES, NAMES);
    assert.deepStrictEqual([legacy.res1, legacy.color], ['#ff8800', null]);
});

test('a value doesn\'t carry across units', () => {
    const cap = { ...M.newCapability(0, 9), preset: 'StrobeFrequency', res1: '5' };
    M.setCapabilityPreset(cap, 'PrismEffectOn', RESOURCES);
    assert.deepStrictEqual(resources(cap), ['PrismEffectOn', null, null]);
    cap.res1 = '3';
    M.setCapabilityPreset(cap, 'StrobeFreqRange', RESOURCES);
    assert.deepStrictEqual(resources(cap), ['StrobeFreqRange', null, null]);
});

test('a colour preset starts white, and a second colour starts as the first', () => {
    const cap = M.newCapability(0, 9);
    M.setCapabilityPreset(cap, 'ColorMacro', RESOURCES);
    assert.deepStrictEqual(resources(cap), ['ColorMacro', '#ffffff', null]);
    cap.res1 = '#ff0000';
    M.setCapabilityPreset(cap, 'ColorDoubleMacro', RESOURCES);
    assert.deepStrictEqual(resources(cap), ['ColorDoubleMacro', '#ff0000', '#ff0000']);
    cap.res2 = '#0000ff';
    M.setCapabilityPreset(cap, 'ColorMacro', RESOURCES);
    assert.deepStrictEqual(resources(cap), ['ColorMacro', '#ff0000', null]);
});

test('resources carry over only where they mean the same', () => {
    const cap = { ...M.newCapability(0, 9), preset: 'StrobeFrequency', res1: '5' };
    M.setCapabilityPreset(cap, 'StrobeFreqRange', RESOURCES);
    assert.deepStrictEqual(resources(cap), ['StrobeFreqRange', '5', null]);
    M.setCapabilityPreset(cap, 'GoboMacro', RESOURCES);
    assert.deepStrictEqual(resources(cap), ['GoboMacro', '', null]);     // no picture yet
    cap.res1 = 'Others/open.svg';
    M.setCapabilityPreset(cap, 'GoboShakeMacro', RESOURCES);
    assert.deepStrictEqual(resources(cap), ['GoboShakeMacro', 'Others/open.svg', null]);
    M.setCapabilityPreset(cap, 'Alias', RESOURCES);
    assert.deepStrictEqual(resources(cap), ['Alias', null, null]);
    M.setCapabilityPreset(cap, '', RESOURCES);
    assert.strictEqual(cap.preset, null);
});

test('the old Color and Res attributes become Res1/Res2 or go', () => {
    const colour = { ...M.newCapability(0, 9), color: '#ff0000', color2: '#00ff00' };
    M.setCapabilityPreset(colour, 'ColorDoubleMacro', RESOURCES);
    assert.deepStrictEqual([colour.res1, colour.res2, colour.color, colour.color2], ['#ff0000', '#00ff00', null, null]);
    const picture = { ...M.newCapability(0, 9), res: 'Others/rainbow.png' };
    M.setCapabilityPreset(picture, 'GoboMacro', RESOURCES);
    assert.deepStrictEqual([picture.res1, picture.res], ['Others/rainbow.png', null]);
    const other = { ...M.newCapability(0, 9), res: 'Others/rainbow.png' };
    M.setCapabilityPreset(other, 'StrobeFrequency', RESOURCES);
    assert.deepStrictEqual([other.res1, other.res], [null, null]);
});

test('channel lists read and write as people count', () => {
    assert.deepStrictEqual(M.parseChannelList('1-3, 7', 8), [0, 1, 2, 6]);
    assert.deepStrictEqual(M.parseChannelList('1 – 3 7;8', 8), [0, 1, 2, 6, 7]);
    assert.deepStrictEqual(M.parseChannelList('3-1, 2', 8), [2, 1, 0]);      // a channel once, as QLC+ keeps it
    assert.deepStrictEqual(M.parseChannelList('', 8), []);
    ['0', '9', '1-9', 'red', '1.5', '-2'].forEach(t => assert.strictEqual(M.parseChannelList(t, 8), null, t));
    assert.strictEqual(M.formatChannelList([0, 1, 2, 6]), '1–3, 7');
    assert.strictEqual(M.formatChannelList([4, 0]), '5, 1');
    assert.strictEqual(M.formatChannelList([]), '');
});

test('a new head is the next block of the same size', () => {
    const mode = { channels: Array.from({ length: 10 }, (_, i) => ({ name: `C${i}`, acts_on: null })), heads: [] };
    assert.deepStrictEqual(M.addHead(mode), []);
    mode.heads = [[0, 1, 2]];
    assert.deepStrictEqual(M.addHead(mode), [3, 4, 5]);
    assert.deepStrictEqual(M.addHead(mode), [6, 7, 8]);
    assert.deepStrictEqual(M.addHead(mode), []);                 // no room for another three
    mode.heads = [[0, 4]];
    assert.deepStrictEqual(M.addHead(mode), []);                 // not a block
    assert.deepStrictEqual(M.headsOf({ heads: [[0, 1], [1, 2]] }, 1), [1, 2]);
});

test('ActsOn points at another channel of the mode', () => {
    const mode = profile().modes[0];
    assert.strictEqual(M.setActsOn(mode, 0, 3), true);
    assert.strictEqual(mode.channels[0].acts_on, 3);
    assert.strictEqual(M.setActsOn(mode, 0, 0), false);
    assert.strictEqual(M.setActsOn(mode, 0, 9), false);
    assert.strictEqual(mode.channels[0].acts_on, 3);
    assert.strictEqual(M.setActsOn(mode, 0, null), true);
    assert.strictEqual(mode.channels[0].acts_on, null);
});

test('a mode overrides physical data with a copy of the fixture\'s', () => {
    const p = profile();
    M.overridePhysical(p, 0, { Bulb: { Type: '' } });
    assert.deepStrictEqual(p.modes[0].physical, { Bulb: { Type: '' } });
    p.physical = { Bulb: { Type: 'LED' } };
    M.overridePhysical(p, 0, {});
    p.modes[0].physical.Bulb.Type = 'Halogen';
    assert.strictEqual(p.physical.Bulb.Type, 'LED');
});

test('alias choices: modes with the channel, channels to swap out and in', () => {
    const p = profile();
    M.addChannel(p, 'Speed');
    p.modes.push({ name: 'small', physical: null, heads: [], channels: [{ name: 'Red', acts_on: null }] });
    const choices = M.aliasChoices(p, 'Mode', '4ch');
    assert.deepStrictEqual(choices, { modes: ['4ch'], swapOut: ['Red', 'Green', 'Blue'], swapIn: ['Speed'] });
});

test('adding aliases takes the next free choice, and stops when none is left', () => {
    const p = profile();
    const cap = p.channels[3].capabilities[0];
    cap.aliases = [];
    assert.strictEqual(M.addAlias(p, 3, 0), null);              // every channel is in the mode
    M.addChannel(p, 'Speed');
    assert.deepStrictEqual(M.addAlias(p, 3, 0), { mode: '4ch', channel: 'Red', with: 'Speed' });
    assert.deepStrictEqual(M.addAlias(p, 3, 0), { mode: '4ch', channel: 'Green', with: 'Speed' });
    assert.strictEqual(cap.aliases.length, 2);
});

test('moving an alias to another mode keeps the channels that still fit', () => {
    const p = profile();
    M.addChannel(p, 'Speed');
    p.modes.push({ name: 'big', physical: null, heads: [],
        channels: ['Mode', 'Green', 'Speed'].map(name => ({ name, acts_on: null })) });
    const alias = { mode: '4ch', channel: 'Green', with: 'Speed' };
    M.setAliasMode(p, 'Mode', alias, 'big');
    assert.deepStrictEqual(alias, { mode: 'big', channel: 'Green', with: 'Red' });
});
