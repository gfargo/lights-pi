/*
 * Audio → cue suggestions for the timeline editor.
 *
 * Pure maths, no DOM and no network: the editor decodes the audio in the
 * browser, hands the samples (or the stored waveform peaks) to these
 * functions and gets back proposed cues. Nothing here talks to the rig.
 *
 * Loaded by templates/index.html as window.AudioCues, and by
 * tests/js/audio_cues.test.js under node (module.exports).
 *
 * Methods follow the usual music-information-retrieval recipes (as in
 * librosa / madmom), kept dependency-free:
 *   - log-magnitude spectral flux per band for onsets (Böck & Widmer's
 *     SuperFlux, simplified: a 3-bin max filter on the previous frame);
 *   - autocorrelation of the onset curve for the tempo;
 *   - dynamic-programming beat tracking (Ellis 2007, librosa's beat_track),
 *     so beats follow small drifts instead of sitting on a fixed grid;
 *   - loudness sections (drops, pull-backs, builds) from 100 ms blocks.
 * Bands match the Pi's live audio engine (audio_react.py): low 30–150 Hz,
 * mid 150–2000 Hz, high 2–8 kHz.
 *
 * Pipeline:
 *   envelopeFromChannels / envelopeFromPeaks  → env (loudness, bands, flux)
 *   onsetNovelty(env, band?)                   → onset-strength curve
 *   pickOnsets(novelty, hopMs)                 → [{ ms, strength }]
 *   estimateTempo(novelty, hopMs)              → { bpm, periodMs, phaseMs, confidence }
 *   trackBeats(novelty, hopMs, periodMs)       → beat times that follow the music
 *   findSections(env)                          → builds, drops, pull-backs
 *   analyse(env)                               → all of the above
 *   proposeCues(analysis, mapping)             → suggestions to preview
 */
(function (root, factory) {
    const api = factory();
    if (typeof module === 'object' && module.exports) module.exports = api;
    else root.AudioCues = api;
})(typeof self !== 'undefined' ? self : this, function () {
    'use strict';

    // Order is priority: when two moments land together the earlier kind wins.
    const KINDS = ['drop', 'pullback', 'build', 'hit', 'low', 'mid', 'high', 'beat'];
    const POINT_KINDS = ['hit', 'low', 'mid', 'high'];
    const BANDS = { low: [30, 150], mid: [150, 2000], high: [2000, 8000] };
    const FFT_N = 1024;

    /* ── FFT (radix-2, in place) ── */

    const fftCache = new Map();
    function fftPlan(n) {
        if (fftCache.has(n)) return fftCache.get(n);
        const bits = Math.log2(n);
        const rev = new Uint32Array(n);
        for (let i = 0; i < n; i++) {
            let r = 0;
            for (let b = 0; b < bits; b++) r |= ((i >> b) & 1) << (bits - 1 - b);
            rev[i] = r;
        }
        const cos = new Float64Array(n / 2), sin = new Float64Array(n / 2);
        for (let i = 0; i < n / 2; i++) { cos[i] = Math.cos(-2 * Math.PI * i / n); sin[i] = Math.sin(-2 * Math.PI * i / n); }
        const win = new Float64Array(n);
        for (let i = 0; i < n; i++) win[i] = 0.5 - 0.5 * Math.cos(2 * Math.PI * i / n);
        const plan = { n, rev, cos, sin, win };
        fftCache.set(n, plan);
        return plan;
    }

    function fft(plan, re, im) {
        const n = plan.n, rev = plan.rev;
        for (let i = 0; i < n; i++) {
            const j = rev[i];
            if (j > i) { let t = re[i]; re[i] = re[j]; re[j] = t; t = im[i]; im[i] = im[j]; im[j] = t; }
        }
        for (let size = 2; size <= n; size <<= 1) {
            const half = size >> 1, step = n / size;
            for (let start = 0; start < n; start += size) {
                for (let k = 0; k < half; k++) {
                    const wr = plan.cos[k * step], wi = plan.sin[k * step];
                    const a = start + k, b = a + half;
                    const xr = re[b] * wr - im[b] * wi, xi = re[b] * wi + im[b] * wr;
                    re[b] = re[a] - xr; im[b] = im[a] - xi;
                    re[a] += xr; im[a] += xi;
                }
            }
        }
    }

    /* ── envelopes ── */

    // Per hop: loudness (RMS), each band's level, each band's spectral flux
    // and the spectral centroid. The audio is mixed to mono and decimated to
    // ~22 kHz first (an FFT of 1024 then gives ~21 Hz bins, enough for the
    // kick band).
    function envelopeFromChannels(channels, sampleRate, hopMs = 10) {
        const empty = { hopMs, rms: new Float32Array(0), bands: null, flux: null, centroid: null };
        if (!channels || !channels.length || !(sampleRate > 0)) return empty;
        const len = channels[0].length, nc = channels.length;
        const dec = Math.max(1, Math.floor(sampleRate / 20000));
        const sr = sampleRate / dec;
        const m = Math.floor(len / dec);
        if (!m) return empty;
        const x = new Float32Array(m);
        for (let j = 0; j < m; j++) {
            let s = 0;
            for (let d = 0; d < dec; d++) { const i = j * dec + d; for (let c = 0; c < nc; c++) s += channels[c][i]; }
            x[j] = s / (dec * nc);
        }
        const hop = Math.max(1, Math.round(sr * hopMs / 1000));
        const n = Math.ceil(m / hop);
        const plan = fftPlan(FFT_N);
        const nb = FFT_N / 2 + 1, binHz = sr / FFT_N;
        const ranges = {};
        for (const [name, [lo, hi]] of Object.entries(BANDS)) {
            ranges[name] = [Math.max(1, Math.ceil(lo / binHz)), Math.min(nb, Math.ceil(hi / binHz))];
        }
        const rms = new Float32Array(n), centroid = new Float32Array(n);
        const bands = { low: new Float32Array(n), mid: new Float32Array(n), high: new Float32Array(n) };
        const flux = { low: new Float32Array(n), mid: new Float32Array(n), high: new Float32Array(n) };
        const re = new Float64Array(FFT_N), im = new Float64Array(FFT_N);
        // Log magnitudes of the last two frames: flux compares with 2 back (20 ms).
        let prev2 = new Float32Array(nb), prev1 = new Float32Array(nb), cur = new Float32Array(nb);
        const mags = new Float32Array(nb);
        const scale = FFT_N / 4;   // Hann-windowed magnitude → ~amplitude
        for (let f = 0; f < n; f++) {
            const h0 = f * hop, h1 = Math.min(m, h0 + hop);
            let s = 0;
            for (let i = h0; i < h1; i++) s += x[i] * x[i];
            rms[f] = Math.sqrt(s / Math.max(1, h1 - h0));
            const w0 = h0 + (hop >> 1) - FFT_N / 2;
            for (let i = 0; i < FFT_N; i++) {
                const k = w0 + i;
                re[i] = (k >= 0 && k < m ? x[k] : 0) * plan.win[i];
                im[i] = 0;
            }
            fft(plan, re, im);
            let num = 0, den = 0;
            for (let k = 0; k < nb; k++) {
                const mag = Math.sqrt(re[k] * re[k] + im[k] * im[k]) / scale;
                mags[k] = mag;
                cur[k] = Math.log1p(100 * mag);
                num += k * binHz * mag; den += mag;
            }
            centroid[f] = den > 0 ? num / den : 0;
            for (const name of ['low', 'mid', 'high']) {
                const [a, b] = ranges[name];
                let e = 0, fl = 0;
                for (let k = a; k < b; k++) {
                    e += mags[k] * mags[k];
                    // SuperFlux-style: compare with the max of the neighbouring
                    // bins two frames back, which ignores vibrato and slides.
                    let p = prev2[k];
                    if (k > 0 && prev2[k - 1] > p) p = prev2[k - 1];
                    if (k + 1 < nb && prev2[k + 1] > p) p = prev2[k + 1];
                    const d = cur[k] - p;
                    if (d > 0) fl += d;
                }
                bands[name][f] = Math.sqrt(e);
                flux[name][f] = f >= 2 ? fl / Math.max(1, b - a) : 0;
            }
            const t = prev2; prev2 = prev1; prev1 = cur; cur = t;
        }
        return { hopMs: (hop * 1000) / sr, rms, bands, flux, centroid };
    }

    // From the waveform the Pi stores ([{peak, rms}] or [[peak, rms]]):
    // coarser (≥ 50 ms) and loudness only, but needs no audio file.
    function envelopeFromPeaks(peaks, resolutionMs) {
        const n = peaks ? peaks.length : 0;
        const rms = new Float32Array(n);
        for (let i = 0; i < n; i++) {
            const p = peaks[i];
            rms[i] = Array.isArray(p) ? (p[1] || 0) : ((p && p.rms) || 0);
        }
        return { hopMs: resolutionMs || 50, rms, bands: null, flux: null, centroid: null };
    }

    /* ── small helpers ── */

    function compress(x) { return Math.log1p(100 * x) / Math.log1p(100); }

    function toDb(x) { return 20 * Math.log10(Math.max(x, 1e-4)); }

    function median(values) {
        if (!values.length) return 0;
        const s = Array.from(values).sort((a, b) => a - b);
        const m = s.length >> 1;
        return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2;
    }

    function percentile(values, p) {
        if (!values.length) return 0;
        const s = Array.from(values).sort((a, b) => a - b);
        const i = Math.min(s.length - 1, Math.max(0, Math.round((p / 100) * (s.length - 1))));
        return s[i];
    }

    // Centred moving average over `width` samples.
    function movingAverage(arr, width) {
        const n = arr.length, out = new Float32Array(n);
        const half = Math.max(0, Math.floor(width / 2));
        const pre = new Float64Array(n + 1);
        for (let i = 0; i < n; i++) pre[i + 1] = pre[i] + arr[i];
        for (let i = 0; i < n; i++) {
            const a = Math.max(0, i - half), b = Math.min(n, i + half + 1);
            out[i] = (pre[b] - pre[a]) / (b - a);
        }
        return out;
    }

    /* ── onsets ── */

    // Onset strength. With a spectrum: one band's flux, or all three added
    // (each is a per-bin mean, so the hats count as much as the kick). From
    // stored peaks: the rise in compressed loudness against ~20 ms back.
    function onsetNovelty(env, band) {
        const n = env.rms.length, out = new Float32Array(n);
        if (env.flux) {
            if (band) return Float32Array.from(env.flux[band]);
            for (let t = 0; t < n; t++) out[t] = env.flux.low[t] + env.flux.mid[t] + env.flux.high[t];
            return out;
        }
        const lag = Math.max(1, Math.round(20 / env.hopMs));
        for (let t = lag; t < n; t++) out[t] = Math.max(0, compress(env.rms[t]) - compress(env.rms[t - lag]));
        return out;
    }

    // Peaks of the novelty curve above a moving threshold (local mean plus
    // `k` standard deviations over ±windowMs), at least minGapMs apart.
    function pickOnsets(novelty, hopMs, opts = {}) {
        const minGapMs = opts.minGapMs != null ? opts.minGapMs : 100;
        const windowMs = opts.windowMs || 1000;
        const k = opts.k != null ? opts.k : 1.5;
        const n = novelty.length;
        if (!n) return [];
        let max = 0;
        for (let i = 0; i < n; i++) if (novelty[i] > max) max = novelty[i];
        if (max <= 0) return [];
        const floor = max * (opts.floor != null ? opts.floor : 0.05);
        const w = Math.max(1, Math.round(windowMs / hopMs));
        const pre = new Float64Array(n + 1), pre2 = new Float64Array(n + 1);
        for (let i = 0; i < n; i++) { pre[i + 1] = pre[i] + novelty[i]; pre2[i + 1] = pre2[i] + novelty[i] * novelty[i]; }
        const gap = Math.max(1, Math.round(minGapMs / hopMs));
        const half = Math.max(1, Math.floor(gap / 2));
        const out = [];
        let lastIdx = -Infinity;
        for (let t = 1; t < n; t++) {
            const v = novelty[t];
            if (v < floor) continue;
            const a = Math.max(0, t - w), b = Math.min(n, t + w + 1), cnt = b - a;
            const mean = (pre[b] - pre[a]) / cnt;
            const sd = Math.sqrt(Math.max(0, (pre2[b] - pre2[a]) / cnt - mean * mean));
            if (v < mean + k * sd) continue;
            let isMax = true;
            for (let j = Math.max(0, t - half); j <= Math.min(n - 1, t + half); j++) {
                if (novelty[j] > v || (novelty[j] === v && j < t)) { isMax = false; break; }
            }
            if (!isMax) continue;
            if (t - lastIdx < gap) {
                // Too close to the previous onset: keep the stronger one.
                const prev = out[out.length - 1];
                if (prev && v > prev.value) { out.pop(); } else continue;
            }
            out.push({ idx: t, value: v });
            lastIdx = t;
        }
        return out.map(o => ({ ms: Math.round(o.idx * hopMs), strength: Math.round((o.value / max) * 1000) / 1000 }));
    }

    /* ── tempo and beats ── */

    // Comb score: mean novelty sampled every `period` frames from `phase`.
    function combScore(novelty, period, phase) {
        let s = 0, c = 0;
        for (let x = phase; x < novelty.length; x += period) {
            const i = Math.round(x);
            // Allow ±1 frame of slack so a slightly off grid still counts.
            let v = novelty[i];
            if (i > 0 && novelty[i - 1] > v) v = novelty[i - 1];
            if (i + 1 < novelty.length && novelty[i + 1] > v) v = novelty[i + 1];
            s += v; c++;
        }
        return c ? s / c : 0;
    }

    // Autocorrelation of the novelty curve, weighted towards ~120 BPM to
    // avoid half/double-tempo picks, then refined with a comb over the
    // whole track for a precise period and the beat phase.
    function estimateTempo(novelty, hopMs, opts = {}) {
        const minBpm = opts.minBpm || 70, maxBpm = opts.maxBpm || 180;
        const n = novelty.length;
        const none = { bpm: null, periodMs: null, phaseMs: 0, confidence: 0 };
        if (n * hopMs < 4000) return none;
        let mean = 0;
        for (let i = 0; i < n; i++) mean += novelty[i];
        mean /= n;
        const x = new Float32Array(n);
        for (let i = 0; i < n; i++) x[i] = novelty[i] - mean;
        let ac0 = 0;
        for (let i = 0; i < n; i++) ac0 += x[i] * x[i];
        if (ac0 <= 0) return none;
        const minLag = Math.max(1, Math.floor(60000 / maxBpm / hopMs));
        const maxLag = Math.min(n - 1, Math.ceil(60000 / minBpm / hopMs));
        let bestLag = -1, bestScore = -Infinity, bestAc = 0;
        for (let lag = minLag; lag <= maxLag; lag++) {
            let s = 0;
            for (let i = lag; i < n; i++) s += x[i] * x[i - lag];
            s /= ac0;
            const bpm = 60000 / (lag * hopMs);
            const w = Math.exp(-0.5 * Math.pow(Math.log2(bpm / 120) / 1.0, 2));
            if (s * w > bestScore) { bestScore = s * w; bestLag = lag; bestAc = s; }
        }
        if (bestLag < 0 || bestAc <= 0) return none;
        // Comb refine: periods within ±1.5 frames of the lag, every phase.
        let best = { score: -Infinity, period: bestLag, phase: 0 };
        for (let p = bestLag - 1.5; p <= bestLag + 1.5001; p += 0.05) {
            if (p < 1) continue;
            for (let ph = 0; ph < p; ph += 1) {
                const sc = combScore(novelty, p, ph);
                if (sc > best.score) best = { score: sc, period: p, phase: ph };
            }
        }
        const periodMs = best.period * hopMs;
        return {
            bpm: Math.round((60000 / periodMs) * 10) / 10,
            periodMs,
            phaseMs: best.phase * hopMs,
            confidence: Math.round(Math.min(1, Math.max(0, bestAc)) * 1000) / 1000,
        };
    }

    function beatGrid(tempo, durationMs) {
        if (!tempo || !tempo.periodMs) return [];
        const out = [];
        for (let t = tempo.phaseMs; t <= durationMs; t += tempo.periodMs) out.push(Math.round(t));
        return out;
    }

    // Dynamic-programming beat tracker (Ellis 2007): each frame's score is
    // its onset strength plus the best earlier beat's score, less a penalty
    // for straying from the expected period. Backtracking from the best
    // last beat gives beats on the onsets that still keep a steady pulse.
    function trackBeats(novelty, hopMs, periodMs, opts = {}) {
        const n = novelty.length;
        if (!periodMs || n < 4) return [];
        const P = periodMs / hopMs;
        const tight = opts.tightness != null ? opts.tightness : 400;
        let mean = 0, sq = 0;
        for (let i = 0; i < n; i++) { mean += novelty[i]; sq += novelty[i] * novelty[i]; }
        mean /= n;
        const sd = Math.sqrt(Math.max(1e-12, sq / n - mean * mean));
        const o = new Float32Array(n);
        for (let i = 0; i < n; i++) o[i] = novelty[i] / sd;
        const score = new Float32Array(n), back = new Int32Array(n).fill(-1);
        const lo = Math.round(2 * P), hi = Math.max(1, Math.round(P / 2));
        for (let t = 0; t < n; t++) {
            let best = -Infinity, arg = -1;
            for (let tau = Math.max(0, t - lo); tau <= t - hi; tau++) {
                const r = Math.log((t - tau) / P);
                const s = score[tau] - tight * r * r;
                if (s > best) { best = s; arg = tau; }
            }
            if (arg >= 0 && best > 0) { score[t] = o[t] + best; back[t] = arg; } else score[t] = o[t];
        }
        // Last beat: the best-scoring frame within the final period.
        let end = n - 1, bestEnd = -Infinity;
        for (let t = Math.max(0, n - Math.ceil(P)); t < n; t++) if (score[t] > bestEnd) { bestEnd = score[t]; end = t; }
        const beats = [];
        for (let t = end; t >= 0; t = back[t]) { beats.push(Math.round(t * hopMs)); if (back[t] < 0) break; }
        beats.reverse();
        // Fill the start with the period if the chain stopped early.
        while (beats.length && beats[0] - periodMs >= 0) beats.unshift(Math.round(beats[0] - periodMs));
        return beats;
    }

    /* ── sections: builds, drops, pull-backs ── */

    // Re-bucket a per-hop amplitude array to `blockMs` blocks (energy mean).
    function reblock(arr, hopMs, blockMs) {
        const ratio = Math.max(1, Math.round(blockMs / hopMs));
        const n = Math.ceil(arr.length / ratio);
        const out = new Float32Array(n);
        for (let b = 0; b < n; b++) {
            let s = 0, c = 0;
            for (let i = b * ratio; i < Math.min(arr.length, (b + 1) * ratio); i++) { s += arr[i] * arr[i]; c++; }
            out[b] = Math.sqrt(s / Math.max(1, c));
        }
        return { blockMs: ratio * hopMs, rms: out };
    }

    function meanRange(arr, a, b) {
        a = Math.max(0, a); b = Math.min(arr.length, b);
        if (b <= a) return NaN;
        let s = 0;
        for (let i = a; i < b; i++) s += arr[i];
        return s / (b - a);
    }

    // Runs where a slow level keeps climbing (never more than tolDb under
    // its running peak), cut short by a drop. Returns block-index ranges.
    function findRises(L2, L05, B, dropIdx, opts) {
        const buildDb = opts.buildDb || 6, minBuildMs = opts.minBuildMs || 4000, tolDb = opts.tolDb || 1.5;
        const n = L2.length, out = [];
        const sec = Math.round(1000 / B);
        let i = 0;
        while (i < n - 1) {
            let peak = L2[i], peakAt = i, j = i + 1;
            for (; j < n; j++) {
                if (L2[j] < peak - tolDb) break;
                if (L2[j] > peak) { peak = L2[j]; peakAt = j; }
            }
            // The build starts where it leaves the quiet part: the last
            // point before the peak within 1 dB of the quietest one.
            let start = i;
            for (let q = i; q < peakAt; q++) if (L2[q] < L2[start]) start = q;
            const floorDb = L2[start] + 1;
            for (let q = peakAt - 1; q > start; q--) if (L2[q] <= floorDb) { start = q; break; }
            let end = peakAt;
            const cut = dropIdx.find(x => x > start && x <= end + sec);
            if (cut != null) end = cut - 1;
            if ((end - start) * B >= minBuildMs) {
                const rise = meanRange(L05, end - sec, end) - meanRange(L05, start, start + sec);
                const lastJump = L05[end] - L05[Math.max(start, end - sec)];
                if (rise >= buildDb && lastJump <= rise * 0.5) out.push({ start, end, rise });
            }
            i = Math.max(peakAt + 1, i + 1);
        }
        return out;
    }

    function findSections(env, opts = {}) {
        const dropDb = opts.dropDb || 6;           // sudden change, dB
        const minGapMs = opts.minGapMs || 8000;    // between drops (or pull-backs)
        const windowMs = opts.windowMs || 3000;    // before/after comparison
        const blk = reblock(env.rms, env.hopMs, 100);
        const B = blk.blockMs, n = blk.rms.length;
        const out = { drops: [], pullbacks: [], builds: [] };
        if (n * B < 2 * windowMs) return out;
        const dbOf = (arr, ms) => Array.from(movingAverage(arr, Math.round(ms / B))).map(toDb);
        const L05 = dbOf(blk.rms, 500), L2 = dbOf(blk.rms, 2000);
        const W = Math.max(2, Math.round(windowMs / B));
        const ws = Math.max(1, Math.round(500 / B));
        const med = median(L05);
        // Band levels in dB (500 ms), to say which band a drop is in.
        const bandDb = env.bands ? Object.fromEntries(Object.keys(BANDS).map(name => [name, dbOf(reblock(env.bands[name], env.hopMs, 100).rms, 500)])) : null;

        // Change score: mean loudness after minus before.
        const d = new Float32Array(n).fill(0);
        for (let i = W; i <= n - W; i++) d[i] = meanRange(L05, i, i + W) - meanRange(L05, i - W, i);
        // Short-scale jump, for telling a drop from a steep build.
        const jumpAt = (i) => meanRange(L05, i, i + ws) - meanRange(L05, i - ws, i);
        const bandChange = (i) => bandDb ? Object.fromEntries(Object.entries(bandDb).map(([name, L]) =>
            [name, Math.round((meanRange(L, i, i + W) - meanRange(L, i - W, i)) * 10) / 10])) : null;

        const gap = Math.round(minGapMs / B);
        const pickExtrema = (sign, threshold) => {
            const found = [];
            for (let i = W; i <= n - W; i++) {
                const v = sign * d[i];
                if (v < threshold) continue;
                let isMax = true;
                for (let j = Math.max(W, i - gap); j <= Math.min(n - W, i + gap); j++) {
                    if (sign * d[j] > v || (sign * d[j] === v && j < i)) { isMax = false; break; }
                }
                if (isMax) found.push(i);
            }
            return found;
        };

        for (const i of pickExtrema(1, dropDb)) {
            // Sharpest short-scale rise within ±1 s: where the drop lands.
            let bi = i, bj = -Infinity;
            for (let j = Math.max(ws, i - 10); j <= Math.min(n - ws, i + 10); j++) {
                const v = jumpAt(j);
                if (v > bj) { bj = v; bi = j; }
            }
            const after = meanRange(L05, bi, bi + W);
            if (bj >= dropDb * 0.5 && after >= med) out.drops.push({ ms: Math.round(bi * B), db: Math.round(d[i] * 10) / 10, bands: bandChange(bi) });
        }
        for (const i of pickExtrema(-1, dropDb)) {
            let bi = i, bj = Infinity;
            for (let j = Math.max(ws, i - 10); j <= Math.min(n - ws, i + 10); j++) {
                const v = jumpAt(j);
                if (v < bj) { bj = v; bi = j; }
            }
            out.pullbacks.push({ ms: Math.round(bi * B), db: Math.round(d[i] * 10) / 10, abrupt: bj <= -dropDb * 0.5, bands: bandChange(bi) });
        }

        // Builds: overall loudness climbing; or, with a spectrum, the high
        // band climbing (a riser or a snare roll over a steady bed).
        const dropIdx = out.drops.map(x => Math.round(x.ms / B));
        const rises = findRises(L2, L05, B, dropIdx, opts).map(r => ({ ...r, riser: false }));
        if (bandDb) {
            const highBlk = reblock(env.bands.high, env.hopMs, 100).rms;
            const H2 = dbOf(highBlk, 2000);
            for (const r of findRises(H2, bandDb.high, B, dropIdx, { ...opts, buildDb: (opts.buildDb || 6) + 2 })) {
                if (!rises.some(x => r.start < x.end && x.start < r.end)) rises.push({ ...r, riser: true });
            }
        }
        rises.sort((a, b) => a.start - b.start);

        // The drop a build leads to. A riser can be as loud overall as what
        // lands after it, so the loudness test above misses the classic dance
        // drop; there the bass lands and stays (and the riser usually stops).
        // Only right where a build ends, so an ordinary chorus that brings
        // the bass in is not a drop.
        if (bandDb) {
            const low = bandDb.low;
            const sec = Math.round(1000 / B);
            for (const r of rises) {
                if (out.drops.some(x => Math.abs(x.ms / B - r.end) <= 2 * sec)) continue;
                let bi = -1, bj = -Infinity;
                for (let j = Math.max(ws, W, r.end - Math.round(1.5 * sec)); j <= Math.min(n - W, r.end + 2 * sec); j++) {
                    const v = meanRange(low, j, j + ws) - meanRange(low, j - ws, j);
                    if (v > bj) { bj = v; bi = j; }
                }
                if (bi < 0 || bj < dropDb) continue;
                const held = meanRange(low, bi, bi + W) - meanRange(low, bi - W, bi);
                if (held < dropDb || meanRange(L05, bi, bi + W) < med) continue;
                if (out.drops.some(x => Math.abs(x.ms / B - bi) < gap)) continue;
                out.drops.push({ ms: Math.round(bi * B), db: Math.round(held * 10) / 10, bands: bandChange(bi), afterBuild: true });
                r.end = bi - 1;  // the build runs up to its drop
                // The riser stopping can read as a pull-back; it is the drop.
                out.pullbacks = out.pullbacks.filter(p => Math.abs(p.ms / B - bi) > sec);
            }
            out.drops.sort((a, b) => a.ms - b.ms);
        }

        for (const r of rises) out.builds.push({ startMs: Math.round(r.start * B), endMs: Math.round(r.end * B), db: Math.round(r.rise * 10) / 10, riser: r.riser });
        return out;
    }

    /* ── everything ── */

    function analyse(env, opts = {}) {
        const durationMs = Math.round(env.rms.length * env.hopMs);
        const novelty = onsetNovelty(env);
        const onsets = pickOnsets(novelty, env.hopMs, opts.onsets);
        // Tempo leans on the kick, which carries the beat in most music.
        let tempoCurve = novelty;
        if (env.flux) { tempoCurve = new Float32Array(novelty.length); for (let i = 0; i < novelty.length; i++) tempoCurve[i] = novelty[i] + env.flux.low[i]; }
        const tempo = estimateTempo(tempoCurve, env.hopMs, opts.tempo);
        const beatMs = tempo.periodMs ? trackBeats(tempoCurve, env.hopMs, tempo.periodMs) : [];
        const bandOnsets = env.flux ? {
            low: pickOnsets(env.flux.low, env.hopMs, opts.onsets),
            mid: pickOnsets(env.flux.mid, env.hopMs, opts.onsets),
            high: pickOnsets(env.flux.high, env.hopMs, opts.onsets),
        } : null;
        const sections = findSections(env, opts.sections);
        // Sections work in 100 ms blocks; land each drop on the strongest
        // onset near it, which is where the hit actually is.
        for (const d of sections.drops) {
            let best = null;
            for (const o of onsets) {
                if (Math.abs(o.ms - d.ms) <= 400 && (!best || o.strength > best.strength)) best = o;
            }
            if (!best) continue;
            // A build that ran up to this drop still does.
            for (const b of sections.builds) if (b.endMs < d.ms && d.ms - b.endMs <= 1000) b.endMs = Math.max(b.startMs, best.ms - 50);
            d.ms = best.ms;
        }
        // Loudness at each beat (slow), for keeping beat cues to loud parts.
        const blk = reblock(env.rms, env.hopMs, 100);
        const slow = movingAverage(blk.rms, Math.round(2000 / blk.blockMs));
        const loudAt = (ms) => toDb(slow[Math.min(slow.length - 1, Math.max(0, Math.round(ms / blk.blockMs)))] || 0);
        const med = median(Array.from(slow).map(toDb));
        // Downbeat guess: which beat of four lines up with the most kick energy.
        let downbeat = 0;
        if (beatMs.length >= 8) {
            const score = [0, 0, 0, 0];
            beatMs.forEach((ms, k) => { score[k % 4] += tempoCurve[Math.min(tempoCurve.length - 1, Math.round(ms / env.hopMs))] || 0; });
            downbeat = score.indexOf(Math.max(...score));
        }
        return {
            durationMs,
            hopMs: env.hopMs,
            fine: !!env.flux,
            tempo,
            beats: beatMs.map((ms, k) => ({ ms, index: k, loud: loudAt(ms) >= med, downbeat: (((k - downbeat) % 4) + 4) % 4 === 0 })),
            onsets,
            bandOnsets,
            ...sections,
        };
    }

    /* ── analysis + mapping → proposed cues ── */

    const SENSITIVITY = {
        low: { pct: 97, gapMs: 4000 },
        medium: { pct: 92, gapMs: 2000 },
        high: { pct: 85, gapMs: 1000 },
        all: { pct: 60, gapMs: 250 },
    };

    // A mapping gives each kind of moment a list of layers that fire
    // together: e.g. a drop = a scene + a rainbow effect + a strobe burst.
    function defaultMapping() {
        return {
            drop: { layers: [{ type: 'scene', value: '', fade_ms: 0 }] },
            pullback: { layers: [{ type: 'scene', value: '', fade_ms: 2000 }] },
            build: { layers: [{ type: 'scene', value: '' }] },
            hit: { layers: [{ type: 'strobe', rate: 12, length_ms: 150 }], sensitivity: 'medium' },
            low: { layers: [], sensitivity: 'medium' },
            mid: { layers: [], sensitivity: 'medium' },
            high: { layers: [], sensitivity: 'medium' },
            beat: { layers: [], every: 4 },
        };
    }

    // Accepts the current shape or the first one ({ type, value, ... } per kind).
    function normalizeMapping(mapping) {
        const base = defaultMapping();
        const src = mapping || {};
        for (const k of KINDS) {
            const m = src[k];
            if (!m) continue;
            if (Array.isArray(m.layers)) base[k] = { ...base[k], ...m, layers: m.layers.filter(l => l && l.type && l.type !== 'off') };
            else if (m.type) {
                const { sensitivity, every, ...layer } = m;
                base[k] = { ...base[k], layers: m.type === 'off' ? [] : [layer] };
                if (sensitivity) base[k].sensitivity = sensitivity;
                if (every) base[k].every = every;
            }
        }
        return base;
    }

    // One layer at one moment → the cues it adds (or null if it isn't set
    // up yet). `spanMs` is the build length: fades, strobes and timed
    // effects then last the whole build.
    function cuesForLayer(layer, atMs, spanMs) {
        const at = Math.max(0, Math.round(atMs));
        const span = spanMs != null ? Math.max(0, Math.round(spanMs)) : null;
        const fadeMs = span != null ? span : (+layer.fade_ms || 0);
        // Always explicit: a cue without fade_ms takes the scene's own
        // fade-in, so a drop set to 0 s would not snap.
        const withFade = (base) => ({ ...base, fade_ms: Math.max(0, Math.round(fadeMs)) });
        switch (layer.type) {
            case 'scene': return layer.value ? [{ at_ms: at, action: 'activate_scene', parameters: withFade({ scene: layer.value }) }] : null;
            case 'palette': return layer.value ? [{ at_ms: at, action: 'apply_palette', parameters: withFade({ palette: layer.value }) }] : null;
            case 'effect': {
                if (!layer.value) return null;
                const out = [{ at_ms: at, action: 'start_effect', parameters: { effect: layer.value } }];
                const len = span != null ? span : (+layer.length_ms || 0);
                if (len > 0) out.push({ at_ms: at + len, action: 'stop_effect', parameters: { effect: layer.value } });
                return out;
            }
            case 'stop_effect': return [{ at_ms: at, action: 'stop_effect', parameters: layer.value ? { effect: layer.value } : {} }];
            case 'blackout': return [{ at_ms: at, action: 'blackout', parameters: {} }];
            case 'strobe': {
                // Strobes whatever look is up; off again after its length.
                const rate = Math.min(20, Math.max(1, +layer.rate || 12));
                const len = span != null ? span : Math.max(50, +layer.length_ms || 150);
                return [
                    { at_ms: at, action: 'strobe', parameters: { rate } },
                    { at_ms: at + len, action: 'strobe', parameters: { rate: 'off' } },
                ];
            }
            case 'intensity': {
                // Brightness of the current look to `level`%, over the fade
                // (the whole build for builds); optionally back after length.
                const level = Math.min(100, Math.max(0, Math.round(+layer.level || 0)));
                const secs = Math.min(600, fadeMs / 1000);
                const out = [{ at_ms: at, action: 'fade', parameters: { target: `${level}%`, duration: String(Math.round(secs * 1000) / 1000) } }];
                const back = layer.back_level;
                const len = +layer.length_ms || 0;
                if (span == null && back !== '' && back != null && len > 0) {
                    const bl = Math.min(100, Math.max(0, Math.round(+back)));
                    out.push({ at_ms: at + len, action: 'fade', parameters: { target: `${bl}%`, duration: String(Math.round(Math.min(600, (+layer.back_fade_ms || 300) / 1000) * 1000) / 1000) } });
                }
                return out;
            }
            default: return null;
        }
    }

    // All the layers of a kind at one moment, in layer order.
    function cuesFor(kindMap, atMs, spanMs) {
        const layers = (kindMap && kindMap.layers) || [];
        const out = [];
        for (const layer of layers) {
            const cues = cuesForLayer(layer, atMs, spanMs);
            if (cues) out.push(...cues);
        }
        return out.length ? out : null;
    }

    // Suggestions: [{ id, kind, at_ms, end_ms, cues, accepted }]. Kinds with
    // no layers (or none set up) add nothing; their counts still come back
    // in `counts` so the dialog can show them.
    function proposeCues(analysis, mapping, opts = {}) {
        const m = normalizeMapping(mapping);
        const maxCues = opts.maxSuggestions || 400;
        const moments = {};
        for (const k of KINDS) moments[k] = [];

        for (const d of analysis.drops || []) moments.drop.push({ at: d.ms, info: d });
        for (const p of analysis.pullbacks || []) moments.pullback.push({ at: p.ms, info: p });
        for (const b of analysis.builds || []) moments.build.push({ at: b.startMs, end: b.endMs, info: b });

        const beatMs = (analysis.beats || []).map(b => b.ms);
        const tempoOk = analysis.tempo && analysis.tempo.confidence >= 0.1;
        const snap = (ms) => {
            if (!beatMs.length || !tempoOk) return ms;
            let lo = 0, hi = beatMs.length - 1;
            while (lo < hi) { const mid = (lo + hi) >> 1; if (beatMs[mid] < ms) lo = mid + 1; else hi = mid; }
            let best = beatMs[lo];
            if (lo > 0 && Math.abs(beatMs[lo - 1] - ms) < Math.abs(best - ms)) best = beatMs[lo - 1];
            return Math.abs(best - ms) <= 70 ? best : ms;
        };
        // Point kinds: the strongest onsets (overall, or in one band), spaced out.
        const pickPoints = (kind, onsets, snapToBeat) => {
            const sens = SENSITIVITY[(m[kind] && m[kind].sensitivity) || 'medium'] || SENSITIVITY.medium;
            const cutoff = percentile(onsets.map(o => o.strength), sens.pct);
            const strong = onsets.filter(o => o.strength >= cutoff).sort((a, b) => b.strength - a.strength);
            const times = [];
            for (const o of strong) {
                const at = snapToBeat ? snap(o.ms) : o.ms;
                if (times.some(t => Math.abs(t - at) < sens.gapMs)) continue;
                times.push(at);
                moments[kind].push({ at, info: o });
            }
            moments[kind].sort((a, b) => a.at - b.at);
        };
        pickPoints('hit', analysis.onsets || [], true);
        if (analysis.bandOnsets) for (const band of ['low', 'mid', 'high']) pickPoints(band, analysis.bandOnsets[band] || [], band === 'low');

        const every = Math.max(1, Math.round(+(m.beat && m.beat.every) || 4));
        (analysis.beats || []).forEach((b) => {
            if (!b.loud) return;
            if (every === 4 ? !b.downbeat : b.index % every !== 0) return;
            moments.beat.push({ at: b.ms, info: b });
        });

        const counts = {};
        for (const k of KINDS) counts[k] = moments[k].length;

        // Sections own their moment: nothing else lands within these windows
        // of a drop or pull-back. Beats also give way to every hit.
        const sectionTimes = [];
        const hitTimes = [];
        const out = [];
        let n = 0;
        for (const kind of KINDS) {
            const map = m[kind];
            for (const mo of moments[kind]) {
                if (out.length >= maxCues) break;
                if (kind === 'pullback' && sectionTimes.some(t => Math.abs(t - mo.at) < 1000)) continue;
                if (POINT_KINDS.includes(kind) && sectionTimes.some(t => Math.abs(t - mo.at) < 500)) continue;
                if (kind === 'beat' && (sectionTimes.concat(hitTimes)).some(t => Math.abs(t - mo.at) < 150)) continue;
                const span = kind === 'build' ? mo.end - mo.at : null;
                const cues = cuesFor(map, mo.at, span);
                if (!cues) continue;
                if (kind === 'drop' || kind === 'pullback') sectionTimes.push(mo.at);
                if (POINT_KINDS.includes(kind)) hitTimes.push(mo.at);
                n += 1;
                out.push({
                    id: 's' + n,
                    kind,
                    at_ms: Math.round(mo.at),
                    end_ms: kind === 'build' ? Math.round(mo.end) : null,
                    cues,
                    accepted: true,
                    info: mo.info,
                });
            }
        }
        out.sort((a, b) => a.at_ms - b.at_ms || KINDS.indexOf(a.kind) - KINDS.indexOf(b.kind));
        return { suggestions: out, counts };
    }

    return {
        KINDS,
        BANDS,
        SENSITIVITY,
        envelopeFromChannels,
        envelopeFromPeaks,
        onsetNovelty,
        pickOnsets,
        estimateTempo,
        beatGrid,
        trackBeats,
        findSections,
        analyse,
        defaultMapping,
        normalizeMapping,
        cuesForLayer,
        cuesFor,
        proposeCues,
        // exposed for tests
        _fft: (re, im) => fft(fftPlan(re.length), re, im),
        _movingAverage: movingAverage,
        _percentile: percentile,
        _median: median,
    };
});
