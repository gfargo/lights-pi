/*
 * Keeps the song in this browser in step with the cue list running on the
 * Pi ("With music" in the timeline toolbar).
 *
 * Pure: no DOM, no network. index.html reads the lights' clock (the cue
 * list's elapsed time from the server, extrapolated between polls) and the
 * <audio> element's state, asks plan() what to do, and does it. The lights
 * are the reference: the song follows them, never the other way round.
 *
 * Drift policy:
 *   - within DEAD_MS: play at normal speed;
 *   - up to SEEK_MS: nudge playbackRate (at most ±MAX_NUDGE) so the song
 *     catches up or waits without an audible jump;
 *   - beyond SEEK_MS: seek, but not again within SEEK_SETTLE_MS (a seek
 *     takes a moment to land, and re-seeking meanwhile stutters).
 *
 * Loaded by templates/index.html as window.MusicSync, and by
 * tests/js/music_sync.test.js under node (module.exports).
 */
(function (root, factory) {
    const api = factory();
    if (typeof module === 'object' && module.exports) module.exports = api;
    else root.MusicSync = api;
})(typeof self !== 'undefined' ? self : this, function () {
    'use strict';

    const DEAD_MS = 40;
    const SEEK_MS = 300;
    const MAX_NUDGE = 0.05;
    const SEEK_SETTLE_MS = 800;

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

    /** playbackRate to close a drift (audio minus lights, ms) inside the nudge band. */
    function nudgeRate(driftMs) {
        if (Math.abs(driftMs) <= DEAD_MS) return 1;
        // Proportional to the drift, at the cap from 100 ms; inaudible on music.
        const r = 1 - Math.max(-MAX_NUDGE, Math.min(MAX_NUDGE, driftMs / 2000));
        return Math.round(r * 1000) / 1000;
    }

    /**
     * What to do to the song now.
     *
     * s = {
     *   enabled:   the "With music" toggle,
     *   lightsMs:  cue list elapsed time, or null when it isn't running,
     *   lightsPaused,
     *   audioMs:   the element's currentTime * 1000,
     *   audioPaused, seeking, ready (readyState >= 1),
     *   durationMs (NaN when unknown),
     *   rate:      current playbackRate,
     *   sinceSeekMs: time since this code last sought (Infinity if never),
     *   other:     something else (the virtual rig) is playing the song,
     * }
     *
     * Returns { action, at?, rate? }:
     *   'none'  leave it;
     *   'pause' stop the song (lights stopped/paused, past the end, toggle off);
     *   'play'  set currentTime = at (s), rate, and play;
     *   'seek'  set currentTime = at (s) while it keeps playing;
     *   'rate'  set playbackRate = rate.
     */
    function plan(s) {
        if (s.other) return { action: 'none' };
        const playing = s.ready && !s.audioPaused;
        const stop = () => (playing ? { action: 'pause' } : { action: 'none' });
        if (!s.enabled || s.lightsMs == null || s.lightsPaused) return stop();
        if (!s.ready) return { action: 'none' };            // metadata still loading
        const at = startAt(s.lightsMs, s.durationMs);
        if (at == null) return stop();                       // the lights ran past the song
        if (!playing) return { action: 'play', at, rate: 1 };
        if (s.seeking || s.sinceSeekMs < SEEK_SETTLE_MS) return { action: 'none' };
        const drift = s.audioMs - s.lightsMs;
        if (Math.abs(drift) > SEEK_MS) return { action: 'seek', at, rate: 1 };
        const rate = nudgeRate(drift);
        return rate !== s.rate ? { action: 'rate', rate } : { action: 'none' };
    }

    return { plan, startAt, nudgeRate, DEAD_MS, SEEK_MS, MAX_NUDGE, SEEK_SETTLE_MS };
});
