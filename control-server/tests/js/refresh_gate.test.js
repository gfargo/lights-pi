// Tests for static/js/refresh_gate.js. Run: node --test control-server/tests/js/*.test.js
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const RG = require(path.join(__dirname, '..', '..', 'static', 'js', 'refresh_gate.js'));

test('due: never loaded, or older than the limit', () => {
    const at = { preshow: 1000 };
    assert.equal(RG.due(at, 'preshow', 1000 + 59_999), false);
    assert.equal(RG.due(at, 'preshow', 1000 + 60_000), true);
    assert.equal(RG.due(at, 'version', 1000), true);
    assert.equal(RG.due({}, 'preshow', 0), true);
    assert.equal(RG.due(null, 'preshow', 0), true);
    assert.equal(RG.due(at, 'preshow', 5000, 3000), true);         // a shorter limit
});

test('due: a time in the future (the clock went back) loads again', () => {
    assert.equal(RG.due({ k: 10_000 }, 'k', 9_000), true);
    assert.equal(RG.due({ k: NaN }, 'k', 9_000), true);
    assert.equal(RG.due({ k: '5' }, 'k', 9_000), true);
});

test('readRelease: the kept tag and its repo within the hour', () => {
    const raw = RG.packRelease('gfargo/lights-pi', 'v2.30.0', 1_000_000);
    const kept = { repo: 'gfargo/lights-pi', tag: 'v2.30.0' };
    assert.deepEqual(RG.readRelease(raw, 1_000_000 + 59 * 60_000), kept);
    assert.equal(RG.readRelease(raw, 1_000_000 + 60 * 60_000), null);
    assert.equal(RG.readRelease(raw, 999_000), null);                         // kept "later" than now
});

test('readRelease: anything unreadable is nothing kept', () => {
    for (const raw of [null, '', 'not json', '[]', 'null', '{"repo":"r","at":1}', '{"repo":"r","tag":"","at":1}',
                       '{"repo":"","tag":"v1","at":1}', '{"repo":"r","tag":"v1"}', '{"repo":"r","tag":5,"at":1}']) {
        assert.equal(RG.readRelease(raw, 2), null, raw);
    }
});

test('every RefreshGate function index.html calls exists', () => {
    const fs = require('node:fs');
    const src = fs.readFileSync(path.join(__dirname, '..', '..', 'templates', 'index.html'), 'utf8');
    const used = [...src.matchAll(/RefreshGate\.(\w+)/g)].map(m => m[1]);
    assert.ok(used.length, 'index.html uses RefreshGate');
    for (const name of used) assert.ok(name in RG, `index.html uses RefreshGate.${name}, which refresh_gate.js doesn't export`);
});
