/*
 * Show mode's song waveform: the running timeline's song drawn under its
 * progress bar, so the operator sees where the loud and quiet passages
 * fall against the next cue.
 *
 * Pure: no DOM, no network. Show mode (templates/show.html) fetches a
 * timeline's stored peaks once per song (/api/cue_lists/<id>/waveform),
 * turns them into one level per pixel column here, and draws them on a
 * canvas only when the song or the bar's width changes.
 *
 * Loaded by the page as window.ShowWaveform, and by
 * tests/js/show_waveform.test.js under node (module.exports).
 */
(function (root, factory) {
    const api = factory();
    if (typeof module === 'object' && module.exports) module.exports = api;
    else root.ShowWaveform = api;
})(typeof self !== 'undefined' ? self : this, function () {
    'use strict';

    const num = (v) => (typeof v === 'number' && Number.isFinite(v) ? v : 0);

    /** Cache key for one timeline's song: a replaced song gets a new version. */
    function key(id, version) {
        return `${id}|${version || ''}`;
    }

    /**
     * One loudness level per stored bucket, scaled so the loudest is 1.
     * Buckets are {peak, rms} objects or [peak, rms] pairs (as the server
     * stores and returns them). RMS shows loud and quiet passages better
     * than peaks, which sit near the top for most mastered music, so it is
     * used whenever the song has any; peaks otherwise.
     */
    function levels(peaks) {
        const list = Array.isArray(peaks) ? peaks : [];
        const peak = new Float32Array(list.length);
        const rms = new Float32Array(list.length);
        let maxPeak = 0, maxRms = 0;
        for (let i = 0; i < list.length; i++) {
            const b = list[i];
            const p = Array.isArray(b) ? num(b[0]) : num(b && b.peak);
            const r = Array.isArray(b) ? num(b[1]) : num(b && b.rms);
            peak[i] = Math.max(0, p);
            rms[i] = Math.max(0, r);
            if (peak[i] > maxPeak) maxPeak = peak[i];
            if (rms[i] > maxRms) maxRms = rms[i];
        }
        const out = maxRms > 0 ? rms : peak;
        const max = maxRms > 0 ? maxRms : maxPeak;
        if (max > 0) for (let i = 0; i < out.length; i++) out[i] /= max;
        return out;
    }

    /**
     * The song's levels resampled to `width` pixel columns across the whole
     * timeline (0 to durationMs). Song time is timeline time minus offsetMs
     * (the song's "starts at"), so columns before the song starts, or after
     * it ends, are 0. Each column takes the loudest bucket it covers, so a
     * short hit isn't lost when many buckets share a column.
     */
    function columns(lv, { resolutionMs, offsetMs = 0, durationMs, width } = {}) {
        const w = Math.max(0, Math.floor(num(width)));
        const out = new Float32Array(w);
        const res = num(resolutionMs), dur = num(durationMs), off = Math.max(0, num(offsetMs));
        const n = lv ? lv.length : 0;
        if (!w || res <= 0 || dur <= 0 || !n) return out;
        const msPerCol = dur / w;
        for (let x = 0; x < w; x++) {
            const t0 = x * msPerCol - off, t1 = (x + 1) * msPerCol - off;
            const start = Math.max(0, Math.floor(t0 / res));
            const end = Math.min(n, Math.ceil(t1 / res));
            let v = 0;
            for (let i = start; i < end; i++) if (lv[i] > v) v = lv[i];
            out[x] = v;
        }
        return out;
    }

    /**
     * Pixel x of each cue across a bar `width` wide, for a thin tick each.
     * Cues at 0 (already on the bar's left edge) and past the end are left
     * out; two cues in one column draw one tick.
     */
    function cueXs(cues, durationMs, width) {
        const dur = num(durationMs), w = Math.floor(num(width));
        if (dur <= 0 || w <= 0 || !Array.isArray(cues)) return [];
        const xs = new Set();
        for (const c of cues) {
            const at = num(c && c.at_ms);
            if (at <= 0 || at > dur) continue;
            xs.add(Math.min(w - 1, Math.round(at / dur * w)));
        }
        return [...xs].sort((a, b) => a - b);
    }

    /**
     * Where the next cue's flag stands on the waveform: `pct` across (0-100),
     * and `flip` when its label (`labelPx` wide, `gapPx` from the line) would
     * run past the right edge of a `widthPx` waveform, so it goes on the left
     * of the line instead. Without sizes it flips past 85%. Null when the cue
     * is outside the timeline (at or before 0, past the end) or there is no
     * length.
     */
    function flag(atMs, durationMs, { widthPx = 0, labelPx = 0, gapPx = 7 } = {}) {
        const at = num(atMs), dur = num(durationMs);
        if (dur <= 0 || at <= 0 || at > dur) return null;
        const pct = at / dur * 100;
        const w = num(widthPx);
        const flip = w > 0 ? pct / 100 * w + gapPx + num(labelPx) > w : pct > 85;
        return { pct, flip };
    }

    return { key, levels, columns, cueXs, flag };
});
