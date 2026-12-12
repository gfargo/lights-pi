/*
 * Moving a timeline's cues with its song. When "Song starts at" changes,
 * every cue that was in time with the music is now early or late by the
 * same amount; the editor offers to move them all by that amount, so each
 * keeps its place in the song (lead-in cues keep their distance from it).
 *
 * Pure: no DOM, no network. index.html asks question() with uiConfirm(),
 * then moves its cues with shift().
 *
 * Loaded by templates/index.html as window.SongShift, and by
 * tests/js/song_shift.test.js under node (module.exports).
 */
(function (root, factory) {
    const api = factory();
    if (typeof module === 'object' && module.exports) module.exports = api;
    else root.SongShift = api;
})(typeof self !== 'undefined' ? self : this, function () {
    'use strict';

    /* Every cue deltaMs later (earlier when negative). A timeline can't run
       before 0:00, so a cue that would lands there; `clamped` counts them.
       The cues are copies; everything but at_ms is kept. */
    function shift(cues, deltaMs) {
        let clamped = 0;
        const out = (cues || []).map((c) => {
            let at = Math.round(c.at_ms + deltaMs);
            if (at < 0) { at = 0; clamped++; }
            return { ...c, at_ms: at };
        });
        return { cues: out, clamped };
    }

    /* A length for a sentence: "2.5 s", "1 s", "0.25 s", "1:05", "1:05.5". */
    function amount(ms) {
        ms = Math.round(Math.abs(ms));
        const secs = (n) => String(+(n / 1000).toFixed(3));
        if (ms < 60000) return `${secs(ms)} s`;
        const m = Math.floor(ms / 60000), rest = ms - m * 60000;
        const s = secs(rest);
        return `${m}:${rest < 10000 ? '0' : ''}${s}`;
    }

    /* The confirm() text. startsAt: the new start, already formatted.
       unsaved: the editor has changes of its own, so the move isn't saved
       for them (saving would save those too). */
    function question({ deltaMs, startsAt, count, clamped = 0, unsaved = false }) {
        const by = amount(deltaMs), dir = deltaMs > 0 ? 'later' : 'earlier';
        const what = count === 1 ? 'the cue' : `all ${count} cues`;
        const lines = [
            `The song will start at ${startsAt}, ${by} ${dir} than now.`,
            '',
            `Move ${what} ${by} ${dir} too, so they stay in time with the music?`,
        ];
        if (clamped) {
            lines.push(`${clamped === 1 ? '1 cue is' : `${clamped} cues are`} less than ${by} in, so ${clamped === 1 ? 'it goes' : 'they go'} to 0:00.`);
        }
        lines.push('', unsaved
            ? 'OK moves them; you have unsaved changes, so save to keep them. Cancel moves only the song.'
            : 'OK moves them and saves the timeline. Cancel moves only the song.');
        return lines.join('\n');
    }

    return { shift, amount, question };
});
