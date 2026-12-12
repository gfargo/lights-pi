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

    /* ── Capability resources ──
       `resources` is the server's options.resources (qxf.RESOURCES): for each
       preset that keeps something in Res1/Res2, its kind and units. */

    const RESOURCE_COUNT = { color: 1, colors: 2, picture: 1, value: 1, range: 2 };
    const RESOURCE_FAMILY = { color: 'color', colors: 'color', picture: 'picture', value: 'number', range: 'number' };
    const HEX = /^#[0-9a-f]{6}$/i;

    function isColour(value) {
        return typeof value === 'string' && HEX.test(value);
    }

    /* The #rrggbb QLC+ saves for a colour it reads with Qt's QColor(value)
       (#rgb, #rrggbb, #aarrggbb, #rrrgggbbb, #rrrrggggbbbb, or a name in
       `names`: the server's options.colour_names), or null when Qt rejects it.
       Mirrors qxf.qt_colour. */
    function canonicalColour(value, names) {
        if (typeof value !== 'string' || !value) return null;
        if (value[0] !== '#') return (names && names[value.replace(/[ \t]/g, '').toLowerCase()]) || null;
        const digits = value.slice(1);
        const size = { 3: 1, 6: 2, 8: 2, 9: 3, 12: 4 }[digits.length];
        if (!size || !/^[0-9a-f]+$/i.test(digits)) return null;
        const fields = [];
        for (let i = 0; i < digits.length; i += size) fields.push(parseInt(digits.slice(i, i + size), 16));
        const wide = { 1: v => v * 0x1111, 2: v => v * 0x101, 3: v => (v << 4) | (v >> 8), 4: v => v }[size];
        return '#' + fields.slice(-3).map(wide)                                   // #aarrggbb: no alpha
            .map(w => ((w - (w >> 8) + 0x80) >> 8).toString(16).padStart(2, '0')).join('');   // Qt's qt_div_257
    }

    function resourceKind(preset, resources) {
        const entry = preset && resources ? resources[preset] : null;
        return entry ? entry.kind : null;
    }

    /* Change a range's preset. Resources carry over where they mean the same
       thing in the same units (a colour into a two-colour macro, a frequency
       into a frequency range; not Hz into prism faces). The old Res and Color
       attributes go: QLC+ reads them as a gobo or colour preset of their own,
       whatever Preset says. A colour QLC+ reads, written another way, comes
       over as the #rrggbb QLC+ would save; `names` is options.colour_names. */
    function setCapabilityPreset(cap, preset, resources, names) {
        const units = p => (p && resources && resources[p] ? resources[p].units : null);
        let from = resourceKind(cap.preset, resources), fromUnits = units(cap.preset);
        let res = [cap.res1, cap.res2];
        if (cap.color) { from = 'colors'; fromUnits = null; res = [cap.color, cap.color2]; }
        else if (cap.res) { from = 'picture'; fromUnits = null; res = [cap.res, null]; }
        const to = resourceKind(preset, resources);
        const keep = to && from && RESOURCE_FAMILY[to] === RESOURCE_FAMILY[from] && units(preset) === fromUnits;
        const count = to ? RESOURCE_COUNT[to] : 0;
        cap.preset = preset || null;
        cap.res = cap.color = cap.color2 = null;
        cap.res1 = keep && count >= 1 ? res[0] : null;
        cap.res2 = keep && count >= 2 ? res[1] : null;
        if (RESOURCE_FAMILY[to] === 'color') {
            cap.res1 = canonicalColour(cap.res1, names) || '#ffffff';
            if (count === 2) cap.res2 = canonicalColour(cap.res2, names) || cap.res1;
        }
        if (to === 'picture' && cap.res1 == null) cap.res1 = '';     // QLC+ writes Res1="" for no picture
    }

    /* ── Heads and ActsOn: positions in the mode, 0-based; people count from 1 ── */

    /* "1–3, 7" → [0, 1, 2, 6], or null when a part isn't a channel of the
       mode. A channel named twice counts once, as in QLC+. */
    function parseChannelList(text, count) {
        const parts = String(text).replace(/[–—]/g, '-').replace(/\s*-\s*/g, '-').split(/[,;\s]+/).filter(Boolean);
        const out = [];
        for (const part of parts) {
            const m = /^(\d+)(?:-(\d+))?$/.exec(part);
            if (!m) return null;
            const a = Number(m[1]), b = m[2] ? Number(m[2]) : a;
            if (a < 1 || b < 1 || a > count || b > count) return null;
            const step = a <= b ? 1 : -1;
            for (let n = a; ; n += step) {
                if (!out.includes(n - 1)) out.push(n - 1);
                if (n === b) break;
            }
        }
        return out;
    }

    /* [0, 1, 2, 6] → "1–3, 7" */
    function formatChannelList(positions) {
        const runs = [];
        positions.forEach(n => {
            const run = runs[runs.length - 1];
            if (run && Number.isInteger(n) && n === run[1] + 1) run[1] = n;
            else runs.push([n, n]);
        });
        return runs.map(([a, b]) => (a === b ? `${a + 1}` : `${a + 1}–${b + 1}`)).join(', ');
    }

    /* A new head: the block after the last one, the same size, while the
       last is a block and the mode has room; else empty, to fill in. */
    function addHead(mode) {
        const last = mode.heads[mode.heads.length - 1];
        let head = [];
        if (last && last.length && last.every((n, i) => Number.isInteger(n) && n === last[0] + i)) {
            const start = last[last.length - 1] + 1;
            if (start + last.length <= mode.channels.length) head = last.map((_, i) => start + i);
        }
        mode.heads.push(head);
        return head;
    }

    /* The heads (1-based) a mode's channel is in. */
    function headsOf(mode, position) {
        return mode.heads.flatMap((head, h) => (head.includes(position) ? [h + 1] : []));
    }

    /* Null: no ActsOn. A channel doesn't act on itself. */
    function setActsOn(mode, position, target) {
        const entry = mode.channels[position];
        if (!entry) return false;
        if (target === position || (target != null && !mode.channels[target])) return false;
        entry.acts_on = target == null ? null : target;
        return true;
    }

    /* A mode's own physical data, starting from the fixture's (or `blank`). */
    function overridePhysical(profile, index, blank) {
        profile.modes[index].physical = JSON.parse(JSON.stringify(profile.physical || blank));
    }

    /* ── Aliases: while the range is set, in `mode`, swap `channel` out for `with` ── */

    /* What an alias on the named channel can name: the modes the channel is
       in; and in one of them, the other channels it could swap out and the
       channels outside the mode it could swap in. */
    function aliasChoices(profile, channelName, modeName) {
        const modes = profile.modes.filter(m => m.channels.some(e => e.name === channelName)).map(m => m.name);
        const mode = profile.modes.find(m => m.name === modeName);
        const inMode = mode ? mode.channels.map(e => e.name) : [];
        return {
            modes,
            swapOut: inMode.filter(n => n !== channelName),
            swapIn: profile.channels.map(c => c.name).filter(n => !inMode.includes(n)),
        };
    }

    /* Adds an alias to a range with the first free choice, or returns null
       when there's none: the channel is in no mode with another channel, or
       every channel is in that mode. */
    function addAlias(profile, channelIndex, capIndex) {
        const channel = profile.channels[channelIndex];
        const cap = channel.capabilities[capIndex];
        for (const mode of aliasChoices(profile, channel.name).modes) {
            const choices = aliasChoices(profile, channel.name, mode);
            const taken = new Set(cap.aliases.filter(a => a.mode === mode).map(a => a.channel));
            const out = choices.swapOut.find(n => !taken.has(n));
            if (out && choices.swapIn.length) {
                const alias = { mode, channel: out, with: choices.swapIn[0] };
                cap.aliases.push(alias);
                return alias;
            }
        }
        return null;
    }

    /* Point an alias at another mode, keeping its channels where they still fit. */
    function setAliasMode(profile, channelName, alias, modeName) {
        const choices = aliasChoices(profile, channelName, modeName);
        alias.mode = modeName;
        if (!choices.swapOut.includes(alias.channel)) alias.channel = choices.swapOut[0] || '';
        if (!choices.swapIn.includes(alias.with)) alias.with = choices.swapIn[0] || '';
    }

    return {
        uniqueName, newCapability, blankProfile, addChannel, renameChannel, removeChannel,
        addToMode, removeFromMode, moveInMode, addMode, renameMode, removeMode,
        nextRange, capabilityAt, setPreset,
        isColour, canonicalColour, resourceKind, setCapabilityPreset,
        parseChannelList, formatChannelList, addHead, headsOf, setActsOn, overridePhysical,
        aliasChoices, addAlias, setAliasMode,
    };
});
