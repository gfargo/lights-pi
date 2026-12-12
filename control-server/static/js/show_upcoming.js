/*
 * The "Coming up" list on the Show mode page (templates/show.html).
 *
 * Pure: no DOM, no network. show.html hands over the cues and the clock and
 * gets back the rows to draw: which cues are still to come, their times, the
 * countdown to the next one, and when the list should scroll back to the top.
 * Keeping it here means it can be tested under node.
 *
 * Loaded by templates/show.html as window.ShowUpcoming, and by
 * tests/js/show_upcoming.test.js under node (module.exports).
 */
(function (root, factory) {
    const api = factory();
    if (typeof module === 'object' && module.exports) module.exports = api;
    else root.ShowUpcoming = api;
})(typeof self !== 'undefined' ? self : this, function () {
    'use strict';

    /** 83000 → "1:23"; negatives clamp to "0:00". Hours roll into minutes ("75:00"). */
    function clock(ms) {
        const t = Math.max(0, Math.floor((Number(ms) || 0) / 1000));
        return `${Math.floor(t / 60)}:${String(t % 60).padStart(2, '0')}`;
    }

    /** Countdown to a cue: rounds up, so "in 0:01" shows until the cue fires, never "in 0:00". */
    function countdown(ms) {
        const left = Math.max(0, Number(ms) || 0);
        return `in ${clock(Math.ceil(left / 1000) * 1000)}`;
    }

    /** "3000" → "3 s", "1500" → "1.5 s", "0"/missing → "". */
    function seconds(ms) {
        const n = Number(ms);
        if (!Number.isFinite(n) || n <= 0) return '';
        const s = n / 1000;
        return `${Number.isInteger(s) ? s : s.toFixed(1)} s`;
    }

    /** A timed cue's display name, e.g. "Palette: SW Devil". */
    function listCueLabel(c) {
        const p = (c && c.parameters) || {};
        if (c && c.label) return String(c.label);
        switch (c && c.action) {
            case 'activate_scene': return p.scene || 'Scene';
            case 'start_chase': return `Chase: ${p.chase || ''}`;
            case 'stop_chase': return p.chase ? `Stop chase: ${p.chase}` : 'Stop chase';
            case 'apply_palette': return `Palette: ${p.palette || ''}`;
            case 'start_effect': return `Start ${p.effect || 'effect'}`;
            case 'stop_effect': return p.effect ? `Stop ${p.effect}` : 'Stop effects';
            case 'blackout': return 'Blackout';
            case 'strobe': return p.rate ? `Strobe ${p.rate} Hz` : 'Strobe';
            case 'audio_react': return p.effect ? `Audio react: ${p.effect}` : 'Audio react';
            default: return String((c && c.action) || 'Cue');
        }
    }

    /** The small print under a timed cue: its note, then groups and fade. */
    function listCueDetail(c) {
        const parts = [];
        const groups = Array.isArray(c.groups) ? c.groups.filter(Boolean) : [];
        if (groups.length) parts.push(groups.join(', '));
        const fade = seconds(c.parameters && c.parameters.fade_ms);
        if (fade) parts.push(`${fade} fade`);
        return parts.join(' · ');
    }

    /** Index of the last cue at or before *ms* in cues sorted by at_ms; -1 before the first. */
    function listIndexAt(cues, ms) {
        let idx = -1;
        for (let i = 0; i < cues.length; i++) {
            if (cues[i].at_ms <= ms) idx = i; else break;
        }
        return idx;
    }

    /**
     * Rows for a timed cue list (cues sorted by at_ms).
     * Not running: every cue is still to come, no countdown.
     * Running: cues after the one that last fired; the first carries the
     * countdown. Numbers are 1-based positions in the whole list, as on the
     * timeline.
     */
    function listUpcoming(cues, elapsedMs, running) {
        const list = Array.isArray(cues) ? cues : [];
        const cur = running ? listIndexAt(list, elapsedMs) : -1;
        const rows = [];
        for (let i = cur + 1; i < list.length; i++) {
            const c = list[i];
            rows.push({
                key: `${i}:${c.at_ms}`,
                number: String(i + 1),
                label: listCueLabel(c),
                time: `at ${clock(c.at_ms)}`,
                at_ms: c.at_ms,
                countdown: running && i === cur + 1 ? countdown(c.at_ms - elapsedMs) : '',
                note: c.note ? String(c.note) : '',
                detail: listCueDetail(c),
            });
        }
        return { current: cur, rows };
    }

    /** "fade 3 s · wait 1 s · follows after 2 s": how a stack cue plays.
        A cue that runs a timeline: "timeline 3:12 · follows on at the end". */
    function stackCueTiming(c) {
        const parts = [];
        if (c && c.look && c.look.cue_list != null) {
            const len = c.timeline && c.timeline.duration_ms;
            parts.push(len ? `timeline ${clock(len)}` : 'runs a timeline');
            if (c.follow_ms != null && c.follow_ms !== '') {
                const follow = seconds(c.follow_ms);
                parts.push(follow ? `follows ${follow} after the end` : 'follows on at the end');
            }
            return parts.join(' · ');
        }
        const delay = seconds(c.delay_ms);
        if (delay) parts.push(`wait ${delay}`);
        const fade = seconds(c.fade_ms);
        parts.push(fade ? `fade ${fade}` : 'snap');
        if (c.follow_ms != null && c.follow_ms !== '') {
            const follow = seconds(c.follow_ms);
            parts.push(follow ? `follows after ${follow}` : 'follows on');
        }
        return parts.join(' · ');
    }

    /**
     * Rows for a cue stack: every cue from *nextId* to the end. With no
     * nextId, all cues when *started* is false (nothing fired yet), none
     * when it's true (end of the stack). If nextId isn't in the cues (the
     * stack was edited elsewhere), *fallbackNext* alone.
     */
    function stackUpcoming(cues, nextId, started, fallbackNext) {
        const list = Array.isArray(cues) ? cues : [];
        let from;
        if (nextId == null) from = started ? list.length : 0;
        else from = list.findIndex(c => c.id === nextId);
        const src = from >= 0 ? list.slice(from) : (fallbackNext ? [fallbackNext] : []);
        return src.map((c) => ({
            key: String(c.id),
            number: String(c.number_text != null ? c.number_text : c.number),
            label: c.label || 'Untitled cue',
            time: stackCueTiming(c),
            countdown: '',
            note: c.note ? String(c.note) : '',
            detail: '',
        }));
    }

    /**
     * Rows while a stack cue's timeline runs: the timeline's cues still to
     * come (first one with the countdown), then the stack's own next cues.
     * Timeline rows are keyed apart so a stack cue can't collide with them,
     * and marked "·" rather than numbered, so the timeline's own positions
     * aren't read as stack cue numbers.
     */
    function timelineStackUpcoming(timelineCues, elapsedMs, running, stackRows) {
        const up = listUpcoming(timelineCues, elapsedMs, running);
        const rows = up.rows.map(r => ({ ...r, key: `tl:${r.key}`, number: '·', inTimeline: true }));
        return { current: up.current, rows: rows.concat(Array.isArray(stackRows) ? stackRows : []) };
    }

    /**
     * The note to show under Now while a stack cue's timeline runs: the
     * latest note among the timeline's cues that have fired (up to index
     * *idx*), else the stack cue's own note (*stackNote*), which reads as
     * the note for the start of the timeline.
     */
    function timelineNote(timelineCues, idx, stackNote) {
        const cues = Array.isArray(timelineCues) ? timelineCues : [];
        for (let i = Math.min(idx, cues.length - 1); i >= 0; i--) {
            const n = cues[i] && typeof cues[i].note === 'string' ? cues[i].note.trim() : '';
            if (n) return n;
        }
        return stackNote || '';
    }

    /**
     * Should the list jump back to the top? Yes when the next cue changed
     * (a cue fired, the operator went back), or when nobody has touched it
     * for *holdMs*. A hand scroll in the last *holdMs* is left alone.
     */
    function shouldSnap({ nextChanged, lastTouchMs, nowMs, holdMs = 5000, scrollTop = 0 }) {
        if (nextChanged) return true;
        if (scrollTop <= 1) return false;          // already at the top
        if (!lastTouchMs) return true;             // moved by something other than a hand
        return nowMs - lastTouchMs >= holdMs;
    }

    /**
     * The ?known_version= query for the timed-list poll: the version of the
     * cues this page holds for list *id* (*held*: {id, version}), so the
     * server can leave them out while they haven't changed. '' when it holds
     * none for that list.
     */
    function listPollQuery(held, id) {
        return held && held.version && String(held.id) === String(id)
            ? `?known_version=${encodeURIComponent(held.version)}` : '';
    }

    /**
     * The timed list's cues after a poll, sorted by time: the answer's own
     * (*cl*.cues) when it sent them, else the ones the page holds (*held*:
     * {id, version, cues}) when they are that list at that version. null when
     * the answer left them out and the page doesn't hold them (it dropped
     * them meanwhile): skip that answer, the next poll asks for them.
     */
    function listCues(cl, held) {
        if (!cl) return null;
        if (Array.isArray(cl.cues)) return [...cl.cues].sort((a, b) => a.at_ms - b.at_ms);
        if (held && Array.isArray(held.cues) && held.version && held.version === cl.version
            && String(held.id) === String(cl.id)) return held.cues;
        return null;
    }

    /**
     * Whether Show mode keeps asking the Pi for its state. Not while the
     * page is hidden (another app, another tab, the screen off), since
     * nobody sees it then; but yes while ♪ Music is ticked on it, because
     * the page plays the song in step with the lights' clock and has to
     * start, stop or seek it even when the page is out of sight.
     */
    function keepPolling({ hidden, musicOn }) {
        return !hidden || !!musicOn;
    }

    /**
     * How long the Pi has been quiet, in ms, for the lost-connection banner.
     * *wokeAt* is when the page last came back into view after a pause in
     * polling: the quiet before it was the page's own doing, so it is not
     * counted. 0 before the first answer (*lastOk* 0), as before.
     */
    function linkQuiet({ now, lastOk, wokeAt }) {
        if (!lastOk) return 0;
        return Math.max(0, now - Math.max(lastOk, wokeAt || 0));
    }

    /**
     * Keeps state answers in the order their requests were sent. A poll sent
     * just before a GO can be answered just after it; applied, it would show
     * the cue the GO has just left for up to a poll (and a press in that
     * window is refused as stale). Each request takes a ticket when it is
     * sent; an answer is fresh unless a later ticket's answer is already shown.
     *
     * A press's own answer is never the stale one: the Pi built it after
     * doing the press, whatever order the requests went out in (a poll sent
     * after the GO can still be answered from before it). So a press does
     * not ask fresh(): it calls settled(), which makes every request sent so
     * far old news, and shows its answer.
     *
     *   const order = answerOrder();
     *   const t = order.ticket();          // when sending a poll
     *   if (order.fresh(t)) apply(answer); // when it comes back
     *   order.settled(); apply(state);     // when a press is answered
     */
    function answerOrder() {
        let sent = 0, shown = 0;
        return {
            ticket() { return ++sent; },
            fresh(t) {
                if (!(t > shown)) return false;
                shown = t;
                return true;
            },
            settled() { shown = sent; },
        };
    }

    return { clock, countdown, seconds, listCueLabel, listCueDetail, listIndexAt, listUpcoming,
             stackCueTiming, stackUpcoming, timelineStackUpcoming, timelineNote, shouldSnap,
             listPollQuery, listCues, keepPolling, linkQuiet, answerOrder };
});
