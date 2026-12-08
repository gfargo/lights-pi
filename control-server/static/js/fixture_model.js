/*
 * Fixture model: the edits the fixture profile editor makes to a profile
 * (the shape qxf.py reads and writes). Channels are referred to by name in
 * modes and aliases, and by position in a mode's heads and ActsOn, so
 * renaming, removing and reordering have to keep all of those in step.
 *
 * Pure: no DOM, no network. Loaded by templates/index.html as
 * window.FixtureModel, and by tests/js/fixture_model.test.js under node.
 */
(function (root, factory) {
    const api = factory();
    if (typeof module === 'object' && module.exports) module.exports = api;
    else root.FixtureModel = api;
})(typeof self !== 'undefined' ? self : this, function () {
    'use strict';

    /* "Channel", "Channel 2", "Channel 3"… whichever is free. */
    function uniqueName(base, taken) {
        const used = new Set(taken);
        if (!used.has(base)) return base;
        let n = 2;
        while (used.has(`${base} ${n}`)) n++;
        return `${base} ${n}`;
    }

    function newChannel(name) {
        return { name, default: null, preset: null, group: 'Intensity', byte: 0, colour: null, capabilities: [] };
    }

    function newCapability(min, max) {
        return { min, max, name: '', preset: null, res1: null, res2: null, res: null, color: null, color2: null, aliases: [] };
    }

    function blankProfile() {
        return {
            creator: null, manufacturer: '', model: '', type: 'Color Changer',
            channels: [newChannel('Dimmer')],
            modes: [{ name: '1 Channel', physical: null, channels: [{ name: 'Dimmer', acts_on: null }], heads: [] }],
            physical: null,
        };
    }

    function aliases(profile) {
        return profile.channels.flatMap(ch => ch.capabilities.flatMap(cap => cap.aliases));
    }

    function addChannel(profile, base = 'Channel') {
        const channel = newChannel(uniqueName(base, profile.channels.map(c => c.name)));
        profile.channels.push(channel);
        return channel;
    }

    /* False when another channel has the name: two can't be told apart. */
    function renameChannel(profile, index, name) {
        const old = profile.channels[index].name;
        if (name === old) return true;
        if (profile.channels.some((c, i) => i !== index && c.name === name)) return false;
        profile.channels[index].name = name;
        profile.modes.forEach(mode => mode.channels.forEach(e => { if (e.name === old) e.name = name; }));
        aliases(profile).forEach(a => {
            if (a.channel === old) a.channel = name;
            if (a.with === old) a.with = name;
        });
        return true;
    }

    /* Rewrite a mode's channel list from `order` (old positions, in their new
       order), moving heads and ActsOn with the channels they point at. */
    function reorder(mode, order) {
        const moved = new Map(order.map((old, now) => [old, now]));
        const follow = old => (moved.has(old) ? moved.get(old) : null);
        mode.channels = order.map(old => {
            const entry = mode.channels[old];
            return { name: entry.name, acts_on: entry.acts_on == null ? null : follow(entry.acts_on) };
        });
        mode.heads = mode.heads
            .map(head => head.map(follow).filter(n => n !== null))
            .filter(head => head.length);
    }

    const positions = mode => mode.channels.map((_, i) => i);

    function removeFromMode(mode, position) {
        reorder(mode, positions(mode).filter(i => i !== position));
    }

    function moveInMode(mode, position, delta) {
        const to = position + delta;
        if (position < 0 || position >= mode.channels.length || to < 0 || to >= mode.channels.length) return false;
        const order = positions(mode);
        order.splice(to, 0, order.splice(position, 1)[0]);
        reorder(mode, order);
        return true;
    }

    function addToMode(mode, name) {
        if (mode.channels.some(e => e.name === name)) return false;
        mode.channels.push({ name, acts_on: null });
        return true;
    }

    function removeChannel(profile, index) {
        const name = profile.channels[index].name;
        profile.channels.splice(index, 1);
        // A second channel of the same name (a fault in some library files)
        // still answers to it.
        if (profile.channels.some(c => c.name === name)) return;
        profile.modes.forEach(mode => {
            const at = mode.channels.findIndex(e => e.name === name);
            if (at >= 0) removeFromMode(mode, at);
        });
        profile.channels.forEach(ch => ch.capabilities.forEach(cap => {
            cap.aliases = cap.aliases.filter(a => a.channel !== name && a.with !== name);
        }));
    }

    function addMode(profile, from = null) {
        const source = from == null ? null : profile.modes[from];
        const name = uniqueName(source ? `${source.name} copy` : 'Mode', profile.modes.map(m => m.name));
        const mode = source
            ? { ...JSON.parse(JSON.stringify(source)), name }
            : { name, physical: null, channels: [], heads: [] };
        profile.modes.push(mode);
        return mode;
    }

    function renameMode(profile, index, name) {
        const old = profile.modes[index].name;
        if (name === old) return true;
        if (profile.modes.some((m, i) => i !== index && m.name === name)) return false;
        profile.modes[index].name = name;
        aliases(profile).forEach(a => { if (a.mode === old) a.mode = name; });
        return true;
    }

    function removeMode(profile, index) {
        const name = profile.modes[index].name;
        profile.modes.splice(index, 1);
        profile.channels.forEach(ch => ch.capabilities.forEach(cap => {
            cap.aliases = cap.aliases.filter(a => a.mode !== name);
        }));
    }

    /* The first stretch of 0–255 no range covers, or null when full. */
    function nextRange(capabilities) {
        const taken = capabilities
            .filter(c => Number.isInteger(c.min) && Number.isInteger(c.max) && c.min <= c.max)
            .sort((a, b) => a.min - b.min);
        let free = 0;
        for (const cap of taken) {
            if (cap.min > free) return { min: free, max: Math.min(cap.min - 1, 255) };
            free = Math.max(free, cap.max + 1);
        }
        return free <= 255 ? { min: free, max: 255 } : null;
    }

    function capabilityAt(channel, value) {
        return (channel && channel.capabilities.find(c => value >= c.min && value <= c.max)) || null;
    }

    /* A preset describes the channel completely: QLC+ keeps no group, colour
       or ranges beside it. */
    function setPreset(channel, preset) {
        channel.preset = preset || null;
        if (channel.preset) Object.assign(channel, { group: null, byte: 0, colour: null, capabilities: [] });
        else if (!channel.group) channel.group = 'Intensity';
    }

    return {
        uniqueName, newCapability, blankProfile, addChannel, renameChannel, removeChannel,
        addToMode, removeFromMode, moveInMode, addMode, renameMode, removeMode,
        nextRange, capabilityAt, setPreset,
    };
});
