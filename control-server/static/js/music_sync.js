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
 * keepAnchor() is the other half: a status poll only moves the lights'
 * clock when it disagrees with the running estimate by more than
 * REANCHOR_MS, so the estimate doesn't jitter by a poll's latency.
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
     * True when a polled elapsed time agrees with the running estimate
     * closely enough to keep the estimate (and its anchor) as it is.
     */
    function keepAnchor(estimateMs, polledMs) {
        if (typeof estimateMs !== 'number' || typeof polledMs !== 'number') return false;
        return Math.abs(polledMs - estimateMs) <= REANCHOR_MS;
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
     *   'play'  set currentTime = at (s), rate, and play;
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

    return { plan, startAt, keepAnchor, closeEnough, SEEK_MS, SEEK_SETTLE_MS, REANCHOR_MS };
});
