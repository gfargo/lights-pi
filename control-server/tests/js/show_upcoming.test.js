// Tests for static/js/show_upcoming.js. Run: node --test control-server/tests/js/*.test.js
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const SU = require(path.join(__dirname, '..', '..', 'static', 'js', 'show_upcoming.js'));

const pal = (at_ms, palette, extra = {}) => ({ at_ms, action: 'apply_palette', parameters: { palette }, groups: null, ...extra });
const SW = [
    pal(0, 'SW Intro'),
    pal(30000, 'SW Verse'),
    pal(60000, 'SW Solo'),
    pal(195000, 'SW Devil', { groups: ['front', 'back'], parameters: { palette: 'SW Devil', fade_ms: 1500 } }),
    { at_ms: 240000, action: 'blackout', parameters: {}, groups: null },
    pal(250000, 'SW Outro', { note: 'on the last chord' }),
];

test('clock and countdown', () => {
    assert.equal(SU.clock(0), '0:00');
    assert.equal(SU.clock(83000), '1:23');
    assert.equal(SU.clock(83999), '1:23');
    assert.equal(SU.clock(-5000), '0:00');
    assert.equal(SU.clock(4500000), '75:00');
    assert.equal(SU.countdown(83000), 'in 1:23');
    assert.equal(SU.countdown(82100), 'in 1:23');      // rounds up
    assert.equal(SU.countdown(1), 'in 0:01');          // never "in 0:00" before it fires
    assert.equal(SU.countdown(-20), 'in 0:00');
});

test('seconds', () => {
    assert.equal(SU.seconds(3000), '3 s');
    assert.equal(SU.seconds(1500), '1.5 s');
    assert.equal(SU.seconds(0), '');
    assert.equal(SU.seconds(undefined), '');
});

test('listCueLabel names each action', () => {
    assert.equal(SU.listCueLabel(pal(0, 'SW Devil')), 'Palette: SW Devil');
    assert.equal(SU.listCueLabel({ action: 'activate_scene', parameters: { scene: 'Wash' } }), 'Wash');
    assert.equal(SU.listCueLabel({ action: 'start_chase', parameters: { chase: 'Run' } }), 'Chase: Run');
    assert.equal(SU.listCueLabel({ action: 'stop_effect', parameters: {} }), 'Stop effects');
    assert.equal(SU.listCueLabel({ action: 'blackout' }), 'Blackout');
    assert.equal(SU.listCueLabel({ action: 'strobe', parameters: { rate: 12 } }), 'Strobe 12 Hz');
    assert.equal(SU.listCueLabel({ action: 'mystery', parameters: {} }), 'mystery');
    assert.equal(SU.listCueLabel({ action: 'blackout', label: 'Lights out' }), 'Lights out');
});

test('listIndexAt', () => {
    assert.equal(SU.listIndexAt(SW, -1), -1);
    assert.equal(SU.listIndexAt(SW, 0), 0);
    assert.equal(SU.listIndexAt(SW, 111000), 2);
    assert.equal(SU.listIndexAt(SW, 195000), 3);       // a cue fires at its own time
    assert.equal(SU.listIndexAt(SW, 999999), 5);
    assert.equal(SU.listIndexAt([], 10), -1);
});

test('listUpcoming before the start lists every cue, no countdown', () => {
    const { current, rows } = SU.listUpcoming(SW, 0, false);
    assert.equal(current, -1);
    assert.equal(rows.length, 6);
    assert.equal(rows[0].number, '1');
    assert.equal(rows[0].time, 'at 0:00');
    assert.ok(rows.every(r => r.countdown === ''));
});

test('listUpcoming mid-song drops fired cues and counts down to the next', () => {
    // 1:51 into the song, as in the screenshot: cue 3 is up, cue 4 at 3:15.
    const { current, rows } = SU.listUpcoming(SW, 111000, true);
    assert.equal(current, 2);
    assert.deepEqual(rows.map(r => r.number), ['4', '5', '6']);
    assert.equal(rows[0].label, 'Palette: SW Devil');
    assert.equal(rows[0].time, 'at 3:15');
    assert.equal(rows[0].countdown, 'in 1:24');
    assert.equal(rows[0].detail, 'front, back · 1.5 s fade');
    assert.equal(rows[1].countdown, '');
    assert.equal(rows[2].note, 'on the last chord');
});

test('listUpcoming after the last cue is empty', () => {
    assert.deepEqual(SU.listUpcoming(SW, 300000, true).rows, []);
    assert.deepEqual(SU.listUpcoming([], 0, false).rows, []);
    assert.deepEqual(SU.listUpcoming(null, 0, true).rows, []);
});

test('listUpcoming keys change when a cue fires', () => {
    const before = SU.listUpcoming(SW, 59999, true).rows[0].key;
    const after = SU.listUpcoming(SW, 60000, true).rows[0].key;
    assert.notEqual(before, after);
});

const STACK = [
    { id: 'a', number: 1, number_text: '1', label: 'Preset', fade_ms: 3000 },
    { id: 'b', number: 2, number_text: '2', label: 'Sunset', note: "on 'goodnight'", fade_ms: 0, delay_ms: 1000 },
    { id: 'c', number: 2.5, number_text: '2.5', label: '', fade_ms: 1500, follow_ms: 2000 },
    { id: 'd', number: 3, label: 'Out', fade_ms: 5000, follow_ms: 0 },
];

test('stackCueTiming', () => {
    assert.equal(SU.stackCueTiming(STACK[0]), 'fade 3 s');
    assert.equal(SU.stackCueTiming(STACK[1]), 'wait 1 s · snap');
    assert.equal(SU.stackCueTiming(STACK[2]), 'fade 1.5 s · follows after 2 s');
    assert.equal(SU.stackCueTiming(STACK[3]), 'fade 5 s · follows on');
});

test('stackUpcoming from the next cue to the end', () => {
    const rows = SU.stackUpcoming(STACK, 'b', true);
    assert.deepEqual(rows.map(r => r.number), ['2', '2.5', '3']);
    assert.equal(rows[0].note, "on 'goodnight'");
    assert.equal(rows[1].label, 'Untitled cue');
    assert.equal(rows[2].number, '3');                 // number_text missing → number
});

test('stackUpcoming before the first GO, at the end, and after an edit elsewhere', () => {
    assert.equal(SU.stackUpcoming(STACK, null, false).length, 4);
    assert.equal(SU.stackUpcoming(STACK, null, true).length, 0);
    const lone = SU.stackUpcoming(STACK, 'zz', true, { id: 'zz', number: 9, label: 'New' });
    assert.deepEqual(lone.map(r => r.label), ['New']);
    assert.deepEqual(SU.stackUpcoming(null, 'zz', true), []);
});

test('shouldSnap: a fired cue always snaps; a hand scroll gets its time', () => {
    assert.equal(SU.shouldSnap({ nextChanged: true, lastTouchMs: 1000, nowMs: 1500, scrollTop: 300 }), true);
    assert.equal(SU.shouldSnap({ nextChanged: false, lastTouchMs: 1000, nowMs: 3000, scrollTop: 300 }), false);
    assert.equal(SU.shouldSnap({ nextChanged: false, lastTouchMs: 1000, nowMs: 6000, scrollTop: 300 }), true);
    assert.equal(SU.shouldSnap({ nextChanged: false, lastTouchMs: 1000, nowMs: 6000, scrollTop: 0 }), false);
    assert.equal(SU.shouldSnap({ nextChanged: false, lastTouchMs: 0, nowMs: 6000, scrollTop: 40 }), true);
    assert.equal(SU.shouldSnap({ nextChanged: false, lastTouchMs: 1000, nowMs: 2500, holdMs: 1000, scrollTop: 40 }), true);
});

test('stackCueTiming for a cue that runs a timeline', () => {
    const tl = { id: 't', number: 2, look: { cue_list: '4' }, timeline: { duration_ms: 192000 }, fade_ms: 0, follow_ms: null };
    assert.equal(SU.stackCueTiming(tl), 'timeline 3:12');
    assert.equal(SU.stackCueTiming({ ...tl, follow_ms: 0 }), 'timeline 3:12 · follows on at the end');
    assert.equal(SU.stackCueTiming({ ...tl, follow_ms: 2000 }), 'timeline 3:12 · follows 2 s after the end');
    assert.equal(SU.stackCueTiming({ ...tl, timeline: null }), 'runs a timeline');
});

test('timelineStackUpcoming: the timeline still to come, then the stack', () => {
    const cues = [{ at_ms: 0, action: 'blackout', parameters: {} }, { at_ms: 5000, action: 'blackout', parameters: {} },
                  { at_ms: 9000, action: 'blackout', parameters: {} }];
    const stackRows = SU.stackUpcoming(STACK, STACK[1].id, true);
    const up = SU.timelineStackUpcoming(cues, 6000, true, stackRows);
    assert.equal(up.current, 1);
    assert.deepEqual(up.rows.slice(0, 1).map(r => [r.key, r.number, r.inTimeline]), [['tl:2:9000', '·', true]]);
    assert.equal(up.rows[0].countdown, 'in 0:03');
    assert.equal(up.rows.length, 1 + stackRows.length);
    assert.equal(up.rows[1].key, String(STACK[1].id));
    // At the end of the timeline only the stack is left.
    assert.equal(SU.timelineStackUpcoming(cues, 9500, true, stackRows).rows.length, stackRows.length);
    assert.equal(SU.timelineStackUpcoming(cues, 0, false, null).rows.length, 3);
});

test('timelineNote: the latest fired timeline note, else the stack cue note', () => {
    const cues = [{ at_ms: 0 }, { at_ms: 5000, note: 'fade out music' }, { at_ms: 9000, note: '  ' }, { at_ms: 12000, note: 'blackout on the hit' }];
    assert.equal(SU.timelineNote(cues, -1, 'wait for knights'), 'wait for knights');   // before the first cue
    assert.equal(SU.timelineNote(cues, 0, 'wait for knights'), 'wait for knights');    // first cue has no note
    assert.equal(SU.timelineNote(cues, 1, 'wait for knights'), 'fade out music');
    assert.equal(SU.timelineNote(cues, 2, 'wait for knights'), 'fade out music');      // a blank note doesn't clear it
    assert.equal(SU.timelineNote(cues, 3, 'wait for knights'), 'blackout on the hit');
    assert.equal(SU.timelineNote(cues, 99, null), 'blackout on the hit');
    assert.equal(SU.timelineNote(null, 3, null), '');
});

// ── The timed-list poll asks for the cues only when they changed ──
test('listPollQuery: the version held for that list, else nothing', () => {
    assert.equal(SU.listPollQuery({ id: 4, version: 'ab12' }, '4'), '?known_version=ab12');
    assert.equal(SU.listPollQuery({ id: 4, version: 'a b' }, 4), '?known_version=a%20b');
    assert.equal(SU.listPollQuery({ id: 4, version: 'ab12' }, 5), '');          // another list
    assert.equal(SU.listPollQuery({ id: 4, version: null }, 4), '');             // an older server sent none
    assert.equal(SU.listPollQuery(null, 4), '');
});

test('listCues: the answer\'s cues sorted, else the held ones for that version', () => {
    const sent = { id: 4, version: 'v2', cues: [{ at_ms: 9000 }, { at_ms: 0 }, { at_ms: 5000 }] };
    assert.deepEqual(SU.listCues(sent, null).map(c => c.at_ms), [0, 5000, 9000]);
    assert.deepEqual(sent.cues.map(c => c.at_ms), [9000, 0, 5000]);              // not sorted in place
    const held = { id: 4, version: 'v2', cues: [{ at_ms: 0 }] };
    const left = { id: 4, version: 'v2', cues_unchanged: true };
    assert.equal(SU.listCues(left, held), held.cues);
    // Left out, but the page holds another version, another list or nothing: skip the answer.
    assert.equal(SU.listCues(left, { ...held, version: 'v1' }), null);
    assert.equal(SU.listCues(left, { ...held, id: 5 }), null);
    assert.equal(SU.listCues(left, null), null);
    assert.equal(SU.listCues(null, held), null);
    // An answer with cues always wins, even over held ones of the same version.
    assert.deepEqual(SU.listCues({ ...sent, version: 'v2' }, held).length, 3);
});

test('every ShowUpcoming function show.html calls exists', () => {
    const fs = require('node:fs');
    const src = fs.readFileSync(path.join(__dirname, '..', '..', 'templates', 'show.html'), 'utf8');
    for (const [, name] of src.matchAll(/\bSU\.(\w+)/g)) {
        assert.ok(name in SU, `show.html uses SU.${name}, which show_upcoming.js doesn't export`);
    }
});

test('keepPolling: stops only when the page is hidden and not playing songs', () => {
    assert.equal(SU.keepPolling({ hidden: false, musicOn: false }), true);
    assert.equal(SU.keepPolling({ hidden: false, musicOn: true }), true);
    assert.equal(SU.keepPolling({ hidden: true, musicOn: true }), true);
    assert.equal(SU.keepPolling({ hidden: true, musicOn: false }), false);
    assert.equal(SU.keepPolling({ hidden: true }), false);
});

test('linkQuiet: counts from the last answer, or from coming back into view if later', () => {
    assert.equal(SU.linkQuiet({ now: 10000, lastOk: 0, wokeAt: 0 }), 0);           // no answer yet
    assert.equal(SU.linkQuiet({ now: 10000, lastOk: 7000, wokeAt: 0 }), 3000);
    assert.equal(SU.linkQuiet({ now: 10000, lastOk: 2000, wokeAt: 9500 }), 500);    // hidden for a while: not the Pi's fault
    assert.equal(SU.linkQuiet({ now: 10000, lastOk: 9800, wokeAt: 9500 }), 200);
    assert.equal(SU.linkQuiet({ now: 10000, lastOk: 2000 }), 8000);
    assert.equal(SU.linkQuiet({ now: 1000, lastOk: 2000, wokeAt: 0 }), 0);           // clock stepped back
});

test('answerOrder: a poll answered after a press is not shown, whichever was sent first', () => {
    const order = SU.answerOrder();
    const before = order.ticket();      // poll sent before the GO
    const during = order.ticket();      // poll sent while the GO was on its way
    order.settled();                    // the GO is answered: its state is shown
    assert.equal(order.fresh(before), false);   // either would show the cue the GO left
    assert.equal(order.fresh(during), false);
    const next = order.ticket();
    assert.equal(order.fresh(next), true);
});

test('answerOrder: a poll shown while a press is on its way does not stop the press being shown', () => {
    const order = SU.answerOrder();
    const during = order.ticket();      // answered first, from before the GO took effect
    assert.equal(order.fresh(during), true);
    order.settled();                    // the press never asks fresh(): nothing can discard it
    assert.equal(order.fresh(during), false);
    assert.equal(order.fresh(order.ticket()), true);
});

test('answerOrder: an older poll answered after a newer one is not shown', () => {
    const order = SU.answerOrder();
    const older = order.ticket(), newer = order.ticket();
    assert.equal(order.fresh(newer), true);
    assert.equal(order.fresh(older), false);
});

test('answerOrder: answers in order are all shown; a ticket is shown once', () => {
    const order = SU.answerOrder();
    const a = order.ticket(), b = order.ticket(), c = order.ticket();
    assert.equal(order.fresh(a), true);
    assert.equal(order.fresh(b), true);
    assert.equal(order.fresh(b), false);
    assert.equal(order.fresh(c), true);
});

test('answerOrder: an unanswered request does not block later ones', () => {
    const order = SU.answerOrder();
    order.ticket();                     // timed out, never answered
    const later = order.ticket();
    assert.equal(order.fresh(later), true);
    assert.equal(order.fresh(undefined), false);
});
