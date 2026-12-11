/*
 * Keeps the song in this browser in step with the cue list running on the
 * Pi ("With music" in the timeline toolbar).
 *
 * Pure: no DOM, no network. index.html reads the lights' clock (the cue
 * list's elapsed time from the server, extrapolated between polls) and the
 * <audio> element's state, asks plan() what to do, and does it. The lights
 * are the reference: the song follows them, never the other way round.
 *
 * The song always plays at normal speed. Changing playbackRate makes the
 * browser time-stretch the audio, which crunches and warbles on music, and
 * the two clocks don't need it: both run in real time, so they only drift
 * apart by measurement noise (poll timing, the element's coarse
 * currentTime) or a real event (a jump, a stall while buffering). Noise is
 * ignored; a real gap beyond SEEK_MS gets one seek, and no second one
 * within SEEK_SETTLE_MS (a seek takes a moment to land, and re-seeking
 * meanwhile stutters).
 *
 * A press (Go, From, Jump, Resume) doesn't start the song in the click: it
 * gets it ready there (browsers play audio only from a gesture) and starts
 * it when the Pi answers, at the lights' clock. Started in the click, it ran
 * ahead of the lights by the round trip (more with a save first), and the
 * sync pulled it back, heard as a stutter. Meanwhile plan() is "held".
 *
 * fromPoll() is the other half: a status poll only moves the lights' clock
 * when it disagrees with the running estimate by more than its own delay
 * allows, so a slow answer (the Pi busy firing a cue, a Wi-Fi hiccup)
 * doesn't pull the clock back, and the song with it.
 *
 * anchorPoll() wraps it for Show mode's timed-list poll (templates/show.html).
 *
 * Loaded by templates/index.html and show.html as window.MusicSync, and by
 * tests/js/music_sync.test.js under node (module.exports).
 */
(function (root, factory) {
    const api = factory();
    if (typeof module === 'object' && module.exports) module.exports = api;
    else root.MusicSync = api;
})(typeof self !== 'undefined' ? self : this, function () {
    'use strict';

    const SEEK_MS = 300;
    const SEEK_SETTLE_MS = 800;
    const REANCHOR_MS = 150;

    /**
     * Where the song should start, in seconds, for lights at elapsedMs; null
     * when that's past the song's end (or before it, which can't happen).
     * durationMs may be unknown (NaN/undefined) before metadata: then any
     * non-negative time is allowed.
     */
    function startAt(elapsedMs, durationMs) {
        if (typeof elapsedMs !== 'number' || !(elapsedMs >= 0)) return null;
        if (durationMs > 0 && elapsedMs >= durationMs) return null;
        return elapsedMs / 1000;
    }

    /**
     * What a status poll says about the running lights' clock: null when it
     * agrees with the estimate, else the elapsed time it points to at the
     * moment the answer arrived (see pollVerdict for whether to move).
     *
     * The Pi read its clock somewhere between the request leaving and the
     * answer arriving (rttMs later), so at arrival the lights are at polledMs
     * plus 0 to rttMs. An estimate inside that window, give or take
     * REANCHOR_MS, agrees with the poll. Taking polledMs as "now" pulled the
     * clock back by a slow answer's delay, and the sync then pulled the song
     * back with it: a stutter. Outside the window something really changed
     * (a jump or pause from another device): re-anchor on its middle.
     */
    function fromPoll(estimateMs, polledMs, rttMs) {
        if (typeof polledMs !== 'number' || !Number.isFinite(polledMs)) return null;
        const rtt = typeof rttMs === 'number' && rttMs > 0 ? rttMs : 0;
        if (typeof estimateMs === 'number' && Number.isFinite(estimateMs)
            && estimateMs >= polledMs - REANCHOR_MS && estimateMs <= polledMs + rtt + REANCHOR_MS) return null;
        return polledMs + rtt / 2;
    }

    /**
     * What to do to the song now.
     *
     * s = {
     *   enabled:   the "With music" toggle,
     *   lightsMs:  where the song should be (the cue list's elapsed time minus
 *              "song starts at"; negative in a lead-in), or null when the
 *              list isn't running,
     *   lightsPaused,
     *   audioMs:   the element's currentTime * 1000,
     *   audioPaused, seeking, ready (readyState >= 1),
     *   ended:     the element played to its end (it is then paused there),
     *   durationMs (NaN when unknown),
     *   rate:      current playbackRate,
     *   sinceSeekMs: time since this code last sought (Infinity if never),
     *   other:     something else (the virtual rig) is playing the song,
     *   held:      a press (Go, From, Jump, Resume) is on its way to the Pi:
     *              the song waits for its answer, untouched,
     * }
     *
     * Returns { action, at?, rate? }:
     *   'none'  leave it;
     *   'pause' stop the song (lights stopped/paused, past the end, toggle off);
     *   'play'  set currentTime = at (s), rate, and play (always set it on
     *           an ended element: play() alone starts that from 0:00);
     *   'seek'  set currentTime = at (s) while it keeps playing;
     *   'rate'  set playbackRate = rate (only ever back to 1).
     */
    function plan(s) {
        if (s.other || s.held) return { action: 'none' };
        const playing = s.ready && !s.audioPaused;
        const stop = () => (playing ? { action: 'pause' } : { action: 'none' });
        if (!s.enabled || s.lightsMs == null || s.lightsPaused) return stop();
        if (!s.ready) return { action: 'none' };            // metadata still loading
        const at = startAt(s.lightsMs, s.durationMs);
        if (at == null) return stop();                       // a lead-in before the song, or past its end
        // The song ran a hair ahead of the lights and has already ended:
        // it's done. play() on an ended element starts it over from 0:00,
        // heard as a blip of the opening (and a seek back to the end).
        if (s.ended && s.durationMs - s.lightsMs <= SEEK_MS) return { action: 'none' };
        if (!playing) return { action: 'play', at, rate: 1 };
        if (s.rate !== 1) return { action: 'rate', rate: 1 };
        if (s.seeking || s.sinceSeekMs < SEEK_SETTLE_MS) return { action: 'none' };
        if (Math.abs(s.audioMs - s.lightsMs) > SEEK_MS) return { action: 'seek', at, rate: 1 };
        return { action: 'none' };
    }

    /**
     * True when a paused song is near enough to where it should start
     * (within SEEK_MS) to play from where it is. A seek re-decodes the file
     * and skips or repeats the gap, which is heard as a stutter: resuming
     * after a pause, the song stopped a few dozen ms from the lights.
     */
    function closeEnough(audioMs, songMs) {
        return Number.isFinite(audioMs) && Number.isFinite(songMs) && Math.abs(audioMs - songMs) <= SEEK_MS;
    }

    const JUMP_MS = 2000;

    /**
     * Whether a status poll moves the running lights' clock. Polls are only
     * a check: Go, Jump, Pause and Resume set the clock from the Pi's answer,
     * and both clocks then run in real time. So one disagreeing poll is
     * taken as noise (an answer delayed somewhere we can't see) and waits
     * for the next to confirm it; only a jump of JUMP_MS or more (someone
     * jumped from another device, a cue stack started the list) moves it
     * at once. missed: the previous poll disagreed too.
     *
     * Returns { keep: true } | { wait: true } | { to: elapsedMs }.
     */
    function pollVerdict(estimateMs, polledMs, rttMs, missed) {
        const to = fromPoll(estimateMs, polledMs, rttMs);
        if (to == null) return { keep: true };
        const far = typeof estimateMs !== 'number' || !Number.isFinite(estimateMs) || Math.abs(to - estimateMs) >= JUMP_MS;
        return far || missed ? { to } : { wait: true };
    }

    const RESUME_GRACE_MS = 2000;

    /**
     * Show mode's timed-list poll, after the answer arrived: the lights'
     * clock to keep. Both clocks run in real time, so a poll that agrees
     * keeps the old anchor (the clock, and the music, don't jitter by the
     * poll's latency); pollVerdict decides when one moves it.
     *
     * prev:       the page's last state ({runtime, at, resumedAt}) or null,
     * runtime:    the answer's runtime ({running, paused, elapsed_ms, ...}),
     * rttMs:      that request's round trip,
     * missed:     the previous poll disagreed with the running clock,
     * nowMs:      performance.now() at arrival,
     * estimateMs: the running clock's elapsed time now.
     *
     * Returns { skip: true } for a poll sent before the Pi took a Resume
     * pressed here (it still says paused: keep the press's clock), else
     * { runtime, at, missed }: the runtime to keep (a copy), the
     * performance.now() it holds at, and the new "missed".
     */
    function anchorPoll(prev, runtime, rttMs, missed, nowMs, estimateMs) {
        const was = prev && prev.runtime;
        if (was && was.running && !was.paused && runtime.running && runtime.paused
            && prev.resumedAt && nowMs - prev.resumedAt < RESUME_GRACE_MS) return { skip: true };
        const rt = { ...runtime };
        if (was && was.running && !was.paused && runtime.running && !runtime.paused) {
            const v = pollVerdict(estimateMs, runtime.elapsed_ms, rttMs, missed);
            if (v.to == null) return { runtime: { ...rt, elapsed_ms: was.elapsed_ms }, at: prev.at, missed: !!v.wait };
            return { runtime: { ...rt, elapsed_ms: v.to }, at: nowMs, missed: false };
        }
        if (rt.running && !rt.paused && typeof rt.elapsed_ms === 'number') rt.elapsed_ms += rttMs / 2;
        return { runtime: rt, at: nowMs, missed: false };
    }

    return { plan, startAt, fromPoll, pollVerdict, anchorPoll, closeEnough,
             SEEK_MS, SEEK_SETTLE_MS, REANCHOR_MS, JUMP_MS, RESUME_GRACE_MS };
});
