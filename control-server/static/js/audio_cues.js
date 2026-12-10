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
 *   - loudness sections (drops, pull-backs, builds) from 100 ms blocks;
 *   - section changes from a novelty curve over loudness and timbre
 *     (octave-band shape, brightness, how busy it is), a linear-time
 *     stand-in for Foote's checkerboard kernel;
 *   - tempo per section, with a half/double-time check;
 *   - bars from the low band and the change in the sound's colour on each
 *     beat, and phrases of four bars started again at section moments.
 * Bands match the Pi's live audio engine (audio_react.py): low 30–150 Hz,
 * mid 150–2000 Hz, high 2–8 kHz.
 *
 * Pipeline:
 *   envelopeFromChannels / envelopeFromPeaks  → env (loudness, bands, flux, timbre)
 *   onsetNovelty(env, band?)                   → onset-strength curve
 *   pickOnsets(novelty, hopMs)                 → [{ ms, strength }]
 *   estimateTempo(novelty, hopMs)              → { bpm, periodMs, phaseMs, confidence }
 *   trackBeats(novelty, hopMs, periodMs)       → beat times that follow the music
 *   findSections(env)                          → builds, drops, pull-backs
 *   findChanges(env)                           → section changes, each saying what changed
 *   tempoSections(curve, hopMs, cuts)          → [{ startMs, endMs, bpm, confidence, … }]
 *   trackSectionBeats(curve, hopMs, sections)  → beats through the stretches, one chain where tempos are near
 *   barsAndPhrases(beats, env, sections)       → bar phase per stretch, 4-bar phrases (downbeats, phrases)
 *   analyse(env)                               → all of the above, bursts merged, ending split off
 *   pickChanges(analysis, sensitivity)         → the changes kept at a sensitivity
 *   snapToHint(analysis, ms)                   → the strongest moment near a rough time
 *   tempoAt / tempoMap(analysis)               → the tempo at a time / where it changes
 *   beatMap(analysis)                          → { beats, downbeats, phrases } times, for a player
 *   proposeCues(analysis, mapping)             → suggestions to preview
 */
(function (root, factory) {
    const api = factory();
    if (typeof module === 'object' && module.exports) module.exports = api;
    else root.AudioCues = api;
})(typeof self !== 'undefined' ? self : this, function () {
    'use strict';

    // Order is priority: when two moments land together the earlier kind wins.
    const KINDS = ['drop', 'pullback', 'build', 'change', 'hit', 'low', 'mid', 'high', 'beat'];
    // Kinds that mark a section: nothing smaller lands right on them.
    const SECTION_KINDS = ['drop', 'pullback', 'change'];
    const POINT_KINDS = ['hit', 'low', 'mid', 'high'];
    const BANDS = { low: [30, 150], mid: [150, 2000], high: [2000, 8000] };
    const FFT_N = 1024;
    // Octave-wide bands for the timbre profile behind section changes
    // (a coarse, MFCC-like picture of the spectrum's shape).
    const TIMBRE_EDGES = [30, 60, 120, 250, 500, 1000, 2000, 4000, 8000, 11000];
    const TIMBRE_BLOCK_MS = 100;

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
        const empty = { hopMs, rms: new Float32Array(0), bands: null, flux: null, centroid: null, timbre: null };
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
        // Timbre: mean power in each octave band per 100 ms block.
        const K = TIMBRE_EDGES.length - 1;
        const tBand = new Int8Array(nb).fill(-1);
        for (let k = 1; k < nb; k++) {
            const hz = k * binHz;
            for (let b = 0; b < K; b++) if (hz >= TIMBRE_EDGES[b] && hz < TIMBRE_EDGES[b + 1]) { tBand[k] = b; break; }
        }
        const blockHops = Math.max(1, Math.round(TIMBRE_BLOCK_MS / ((hop * 1000) / sr)));
        const nBlocks = Math.ceil(n / blockHops);
        const tPow = new Float32Array(nBlocks * K);
        const tAcc = new Float64Array(K);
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
                if (tBand[k] >= 0) tAcc[tBand[k]] += mag * mag;
            }
            if ((f + 1) % blockHops === 0 || f === n - 1) {
                const blk = Math.floor(f / blockHops), cnt = f - blk * blockHops + 1;
                for (let b = 0; b < K; b++) { tPow[blk * K + b] = tAcc[b] / cnt; tAcc[b] = 0; }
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
        const timbre = { blockMs: blockHops * (hop * 1000) / sr, k: K, edges: TIMBRE_EDGES.slice(), power: tPow };
        return { hopMs: (hop * 1000) / sr, rms, bands, flux, centroid, timbre };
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
        return { hopMs: resolutionMs || 50, rms, bands: null, flux: null, centroid: null, timbre: null };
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
    // `periodMs` is one period, or an array with the period at each frame
    // (ms; tempo per section), so one chain runs through tempo changes
    // instead of starting again at each.
    function trackBeats(novelty, hopMs, periodMs, opts = {}) {
        const n = novelty.length;
        const perFrame = periodMs && typeof periodMs !== 'number';
        if (!periodMs || n < 4 || (perFrame && periodMs.length < n)) return [];
        const Pof = perFrame ? (t) => periodMs[t] / hopMs : () => periodMs / hopMs;
        const tight = opts.tightness != null ? opts.tightness : 400;
        let mean = 0, sq = 0;
        for (let i = 0; i < n; i++) { mean += novelty[i]; sq += novelty[i] * novelty[i]; }
        mean /= n;
        const sd = Math.sqrt(Math.max(1e-12, sq / n - mean * mean));
        const o = new Float32Array(n);
        for (let i = 0; i < n; i++) o[i] = novelty[i] / sd;
        const score = new Float32Array(n), back = new Int32Array(n).fill(-1);
        for (let t = 0; t < n; t++) {
            const P = Pof(t);
            const lo = Math.round(2 * P), hi = Math.max(1, Math.round(P / 2));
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
        for (let t = Math.max(0, n - Math.ceil(Pof(n - 1))); t < n; t++) if (score[t] > bestEnd) { bestEnd = score[t]; end = t; }
        // Where the chain breaks (a quiet stretch scored nothing), carry on
        // from the best frame about a period earlier, so the beats before
        // still sit on onsets rather than on a grid counted back.
        const beats = [];
        for (let t = end; t >= 0;) {
            beats.push(Math.round(t * hopMs));
            if (back[t] >= 0) { t = back[t]; continue; }
            const P = Pof(t);
            const a = Math.max(0, Math.round(t - 1.5 * P)), b = Math.round(t - 0.5 * P);
            if (b < 0 || t < P) break;
            let arg = -1, bs = -Infinity;
            for (let u = a; u <= b; u++) {
                const r = Math.log((t - u) / P);
                const v = score[u] - tight * r * r;
                if (v > bs) { bs = v; arg = u; }
            }
            if (arg < 0) break;
            t = arg;
        }
        beats.reverse();
        // Fill the start with the period if the chain stopped early.
        const Pms = (ms) => Pof(Math.min(n - 1, Math.max(0, Math.round(ms / hopMs)))) * hopMs;
        while (beats.length && beats[0] - Pms(beats[0]) >= 0) beats.unshift(Math.round(beats[0] - Pms(beats[0])));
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
            // A slow climb that levels off keeps setting tiny new peaks:
            // the build ends where it got within 0.25 dB of the top.
            else for (let q = start; q < end; q++) if (L2[q] >= L2[end] - 0.25) { end = q; break; }
            if ((end - start) * B >= minBuildMs) {
                const base = meanRange(L05, start, start + sec);
                const rise = meanRange(L05, end - sec, end) - base;
                const lastJump = L05[end] - L05[Math.max(start, end - sec)];
                // A climb, not a step: halfway through it has not done most of it.
                const mid = (start + end) >> 1;
                const halfway = meanRange(L05, mid - (sec >> 1), mid + (sec >> 1)) - base;
                if (rise >= buildDb && lastJump <= rise * 0.5 && halfway <= rise * 0.8) out.push({ start, end, rise });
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

    /* ── section changes: a novelty curve over loudness and timbre ── */

    // Mean of arr over blocks of `ratio` samples (plain mean, for flux).
    function blockMean(arr, ratio) {
        const n = Math.ceil(arr.length / ratio), out = new Float32Array(n);
        for (let b = 0; b < n; b++) {
            let s = 0, c = 0;
            for (let i = b * ratio; i < Math.min(arr.length, (b + 1) * ratio); i++) { s += arr[i]; c++; }
            out[b] = c ? s / c : 0;
        }
        return out;
    }

    // Per 100 ms block, the features a section change is measured on:
    // loudness (dB), the spectrum's shape (each octave band's level against
    // the mean of all bands, so it ignores loudness), brightness (the
    // power-weighted mean octave) and how busy it is (onset flux). From the
    // stored waveform only loudness is there.
    function changeFeatures(env) {
        const blk = reblock(env.rms, env.hopMs, TIMBRE_BLOCK_MS);
        const B = blk.blockMs;
        let n = blk.rms.length;
        const raw = { level: Float32Array.from(blk.rms, toDb), energy: blk.rms };
        const dims = [{ name: 'level', x: raw.level, w: 1 }];
        const t = env.timbre;
        if (t && t.power && t.power.length >= t.k) {
            n = Math.min(n, Math.floor(t.power.length / t.k));
            const K = t.k;
            const shape = [];
            for (let b = 0; b < K; b++) shape.push(new Float32Array(n));
            const octave = new Float32Array(n);
            const logs = new Float64Array(K);
            for (let j = 0; j < n; j++) {
                let mean = 0, sp = 0, so = 0;
                for (let b = 0; b < K; b++) {
                    const p = t.power[j * K + b];
                    logs[b] = 10 * Math.log10(p + 1e-10);
                    mean += logs[b];
                    sp += p; so += p * (b + 0.5);
                }
                mean /= K;
                for (let b = 0; b < K; b++) shape[b][j] = Math.max(-40, logs[b] - mean);
                octave[j] = sp > 0 ? so / sp : (j ? octave[j - 1] : K / 2);
            }
            shape.forEach((x, b) => dims.push({ name: 'band' + b, x, w: 1 / K }));
            dims.push({ name: 'octave', x: octave, w: 0.5 });
            raw.octave = octave;
        }
        if (env.flux) {
            const ratio = Math.max(1, Math.round(B / env.hopMs));
            const busy = blockMean(onsetNovelty(env), ratio).subarray(0, n).map(v => Math.log1p(20 * v));
            dims.push({ name: 'busy', x: busy, w: 0.5 });
            raw.busy = busy;
            raw.bands = Object.fromEntries(Object.keys(BANDS).map(name => [name, reblock(env.bands[name], env.hopMs, TIMBRE_BLOCK_MS).rms]));
        }
        // Each feature in units of its typical spread over the track
        // (10th–90th percentile), so no one feature's scale dominates.
        for (const d of dims) {
            d.x = d.x.subarray(0, n);
            const spread = (percentile(d.x, 90) - percentile(d.x, 10)) / 2.56;
            const med = median(d.x);
            const s = spread > 1e-6 ? spread : 1;
            d.z = Float32Array.from(d.x, v => (v - med) / s);
        }
        return { blockMs: B, n, dims, raw };
    }

    // Novelty at each block: how different the `W` blocks after are from
    // the `W` blocks before, per feature the squared change in mean over
    // the pooled variance (so a choppy passage, which varies a lot on both
    // sides, scores low), weighted and averaged, then square-rooted. A
    // cheap stand-in for Foote's checkerboard kernel on a self-similarity
    // matrix, linear in the track length.
    function noveltyCurve(feat, W) {
        const n = feat.n, out = new Float32Array(n);
        if (n < 2 * W + 1) return out;
        const FLOOR = 0.1;
        let wsum = 0;
        const pre = feat.dims.map(d => {
            wsum += d.w;
            const S = new Float64Array(n + 1), S2 = new Float64Array(n + 1);
            for (let i = 0; i < n; i++) { S[i + 1] = S[i] + d.z[i]; S2[i + 1] = S2[i] + d.z[i] * d.z[i]; }
            return { S, S2, w: d.w };
        });
        for (let i = W; i <= n - W; i++) {
            let tot = 0;
            for (const { S, S2, w } of pre) {
                const mb = (S[i] - S[i - W]) / W, ma = (S[i + W] - S[i]) / W;
                const vb = Math.max(0, (S2[i] - S2[i - W]) / W - mb * mb), va = Math.max(0, (S2[i + W] - S2[i]) / W - ma * ma);
                tot += w * (ma - mb) * (ma - mb) / ((vb + va) / 2 + FLOOR);
            }
            out[i] = Math.sqrt(tot / wsum);
        }
        return out;
    }

    const BAND_WORDS = { low: 'bass', mid: 'mids', high: 'highs' };

    // What changed at block i: the 5 s after against the 5 s before.
    function describeChange(feat, i, opts = {}) {
        const W = Math.max(2, Math.round((opts.windowMs || 5000) / feat.blockMs));
        const r = feat.raw, n = feat.n;
        const a0 = Math.max(0, i - W), b1 = Math.min(n, i + W);
        if (i - a0 < 2 || b1 - i < 2) return { label: 'the sound changes', changes: [] };
        const energyDb = (arr, a, b) => { let s = 0; for (let j = a; j < b; j++) s += arr[j] * arr[j]; return toDb(Math.sqrt(s / (b - a))); };
        const dDb = energyDb(r.energy, i, b1) - energyDb(r.energy, a0, i);
        const parts = [];
        const round1 = (v) => Math.round(v * 10) / 10;
        if (Math.abs(dDb) >= 3) parts.push({ what: dDb > 0 ? 'louder' : 'quieter', amount: round1(dDb), unit: 'dB', size: Math.abs(dDb) / 3 });
        if (r.octave) {
            const dOct = meanRange(r.octave, i, b1) - meanRange(r.octave, a0, i);
            if (Math.abs(dOct) >= 0.3) parts.push({ what: dOct > 0 ? 'brighter' : 'darker', amount: round1(dOct), unit: 'octaves', size: Math.abs(dOct) / 0.3 });
        }
        if (r.bands) {
            for (const [band, arr] of Object.entries(r.bands)) {
                const rel = energyDb(arr, i, b1) - energyDb(arr, a0, i) - dDb;
                if (Math.abs(rel) >= 5) parts.push({ what: `${BAND_WORDS[band]} ${rel > 0 ? 'in' : 'out'}`, amount: round1(rel), unit: 'dB', size: Math.abs(rel) / 5 });
            }
        }
        if (r.busy) {
            const d = meanRange(r.busy, i, b1) - meanRange(r.busy, a0, i);
            const base = Math.max(0.05, meanRange(r.busy, a0, i));
            const ratio = (base + d) / base;
            if (ratio >= 1.5 || ratio <= 1 / 1.5) parts.push({ what: ratio > 1 ? 'busier' : 'calmer', amount: round1(ratio), unit: '×', size: Math.abs(Math.log(ratio)) / Math.log(1.5) });
        }
        parts.sort((x, y) => y.size - x.size);
        const label = parts.length ? parts.slice(0, 3).map(p => p.what).join(', ') : 'the sound changes';
        return { label, changes: parts.map(({ size, ...p }) => p) };
    }

    // How strong a change must be (novelty score) for each sensitivity,
    // and at most how many per minute of music.
    const CHANGE_SENSITIVITY = {
        low: { min: 1.4, perMin: 0.75 },
        medium: { min: 1.1, perMin: 1.5 },
        high: { min: 0.85, perMin: 3 },
    };

    // Section changes: peaks of the novelty curve (the mean of a 4 s and a
    // 10 s comparison), at least `minGapMs` apart, each placed on the
    // sharpest short-scale change near it and described.
    function findChanges(env, opts = {}) {
        const feat = changeFeatures(env);
        const B = feat.blockMs, n = feat.n;
        const out = { blockMs: B, novelty: new Float32Array(n), changes: [], feat };
        if (n * B < 20000) return out;
        const n4 = noveltyCurve(feat, Math.round(4000 / B)), n10 = noveltyCurve(feat, Math.round(10000 / B));
        const n1 = noveltyCurve(feat, Math.round(1500 / B));
        const nov = out.novelty;
        for (let i = 0; i < n; i++) nov[i] = (n4[i] + n10[i]) / 2;
        const minScore = opts.minScore != null ? opts.minScore : CHANGE_SENSITIVITY.high.min;
        const gap = Math.round((opts.minGapMs || 8000) / B);
        for (let i = 1; i < n - 1; i++) {
            const v = nov[i];
            if (v < minScore) continue;
            let isMax = true;
            for (let j = Math.max(0, i - gap); j <= Math.min(n - 1, i + gap); j++) {
                if (nov[j] > v || (nov[j] === v && j < i)) { isMax = false; break; }
            }
            if (!isMax) continue;
            // The 4 s and 10 s windows blur the moment; the 1.5 s one finds it.
            let bi = i, bv = -Infinity;
            const r = Math.round(2500 / B);
            for (let j = Math.max(0, i - r); j <= Math.min(n - 1, i + r); j++) if (n1[j] > bv) { bv = n1[j]; bi = j; }
            const d = describeChange(feat, bi);
            out.changes.push({ ms: Math.round(bi * B), score: Math.round(v * 100) / 100, what: d.label, changes: d.changes });
        }
        return out;
    }

    // The changes kept at a sensitivity: above its score, and no more than
    // its count per minute (the strongest win).
    function pickChanges(analysis, sensitivity) {
        const sens = CHANGE_SENSITIVITY[sensitivity] || CHANGE_SENSITIVITY.medium;
        const list = (analysis.changes || []).filter(c => c.score >= sens.min);
        const cap = Math.max(1, Math.round(sens.perMin * (analysis.durationMs || 0) / 60000));
        return list.slice().sort((a, b) => b.score - a.score).slice(0, cap).sort((a, b) => a.ms - b.ms);
    }

    /* ── tempo per section ── */

    // Normalised autocorrelation of x at `lag` frames.
    function autocorr(x, lag) {
        const n = x.length;
        if (lag <= 0 || lag >= n) return 0;
        let mean = 0;
        for (let i = 0; i < n; i++) mean += x[i];
        mean /= n;
        let a0 = 0, s = 0;
        for (let i = 0; i < n; i++) {
            const d = x[i] - mean;
            a0 += d * d;
            if (i >= lag) s += d * (x[i - lag] - mean);
        }
        return a0 > 0 ? s / a0 : 0;
    }

    // The tempo of one stretch, with a half/double-time check on the beat
    // grid it found: off-beats (halfway between beats) nearly as strong as
    // the beats suggest double time; every other beat much weaker than its
    // neighbours suggests half time. Each alternative has a `strength`
    // (0–1) and `likely` when it passes; `octaveUnsure` when either does.
    function sectionTempo(curve, hopMs, opts = {}) {
        const t = estimateTempo(curve, hopMs, opts);
        if (!t.bpm) return { ...t, alternatives: [], octaveUnsure: false };
        const P = t.periodMs / hopMs, ph = t.phaseMs / hopMs;
        const on = Math.max(1e-9, combScore(curve, P, ph));
        const off = combScore(curve, P, ph + P / 2);
        const a = combScore(curve, 2 * P, ph), b = combScore(curve, 2 * P, ph + P);
        const round2 = (v) => Math.round(Math.min(1, Math.max(0, v)) * 100) / 100;
        const alternatives = [];
        const half = Math.round(t.bpm * 5) / 10, dbl = Math.round(t.bpm * 20) / 10;
        if (half >= 40) {
            const strength = round2(1 - Math.min(a, b) / Math.max(1e-9, a, b));
            alternatives.push({ bpm: half, strength, likely: strength >= 0.6 });
        }
        if (dbl <= 240) {
            const strength = round2(off / on);
            alternatives.push({ bpm: dbl, strength, likely: strength >= 0.85 });
        }
        return { ...t, alternatives, octaveUnsure: alternatives.some(x => x.likely) };
    }

    // Cut the track into stretches of steady tempo: at the strongest section
    // moments first (changes, drops, pull-backs), never leaving a stretch
    // shorter than `minMs`; estimate each; then join neighbours that agree
    // (within 4%, or both without a steady beat) and estimate those again.
    function tempoSections(curve, hopMs, cuts, opts = {}) {
        const minMs = opts.minMs || 30000;
        const minConfidence = opts.minConfidence != null ? opts.minConfidence : 0.1;
        const total = curve.length * hopMs;
        const chosen = [0, total];
        for (const c of cuts.slice().sort((a, b) => b.strength - a.strength)) {
            if (chosen.every(x => Math.abs(x - c.ms) >= minMs)) chosen.push(c.ms);
        }
        chosen.sort((a, b) => a - b);
        const estimate = (startMs, endMs) => {
            const a = Math.max(0, Math.round(startMs / hopMs)), b = Math.min(curve.length, Math.round(endMs / hopMs));
            const t = sectionTempo(curve.subarray(a, b), hopMs, opts);
            const steady = t.bpm && t.confidence >= minConfidence;
            return {
                startMs: Math.round(startMs), endMs: Math.round(endMs),
                bpm: steady ? t.bpm : null, confidence: t.confidence,
                periodMs: steady ? t.periodMs : null,
                alternatives: steady ? t.alternatives : [], octaveUnsure: steady ? t.octaveUnsure : false,
            };
        };
        let secs = [];
        for (let i = 0; i + 1 < chosen.length; i++) secs.push(estimate(chosen[i], chosen[i + 1]));
        const agree = (x, y) => (x.bpm == null && y.bpm == null) || (x.bpm && y.bpm && Math.abs(x.bpm - y.bpm) / y.bpm <= 0.04);
        for (let changed = true; changed;) {
            changed = false;
            for (let i = 0; i + 1 < secs.length; i++) {
                if (agree(secs[i], secs[i + 1])) {
                    secs.splice(i, 2, estimate(secs[i].startMs, secs[i + 1].endMs));
                    changed = true;
                    break;
                }
            }
        }
        // Half/double time: when a stretch could as well be at half or double
        // and that matches a neighbour, take the neighbour's octave.
        for (let i = 0; i < secs.length; i++) {
            const s = secs[i];
            if (!s.bpm || !s.octaveUnsure) continue;
            for (const nb of [secs[i - 1], secs[i + 1]]) {
                if (!nb || !nb.bpm || nb.octaveUnsure) continue;
                const alt = s.alternatives.find(a => a.likely && Math.abs(a.bpm - nb.bpm) / nb.bpm <= 0.04);
                if (alt) {
                    s.alternatives = [{ bpm: s.bpm, strength: 1, likely: true }].concat(s.alternatives.filter(a => a !== alt));
                    s.periodMs = s.periodMs * s.bpm / alt.bpm;
                    s.bpm = alt.bpm;
                    s.octaveUnsure = false;
                    s.matchedNeighbour = true;
                    break;
                }
            }
        }
        // Neighbours that now agree become one stretch (the surer estimate's
        // tempo, weighted by length).
        const out = [];
        for (const s of secs) {
            const last = out[out.length - 1];
            if (last && last.bpm && s.bpm && agree(last, s)) {
                const la = last.endMs - last.startMs, lb = s.endMs - s.startMs;
                const bpm = Math.round(((last.bpm * la + s.bpm * lb) / (la + lb)) * 10) / 10;
                Object.assign(last, {
                    endMs: s.endMs, bpm, periodMs: 60000 / bpm,
                    confidence: Math.max(last.confidence, s.confidence),
                    octaveUnsure: last.octaveUnsure && s.octaveUnsure,
                });
            } else out.push(s);
        }
        return out;
    }

    // The tempo at a moment (null where there is no steady beat).
    function tempoAt(analysis, ms) {
        const secs = analysis.tempoSections || [];
        const s = secs.find(x => ms >= x.startMs && ms < x.endMs) || secs[secs.length - 1];
        return s && s.bpm ? s.bpm : null;
    }

    // [{ at_ms, bpm }] where the tempo changes, for a player or the preview:
    // each stretch's tempo as its tracked beats run where it has them.
    function tempoMap(analysis) {
        const out = [];
        for (const s of analysis.tempoSections || []) {
            if (!s.bpm) continue;
            const bpm = s.beatBpm || s.bpm;
            if (out.length && Math.abs(out[out.length - 1].bpm - bpm) < 0.05) continue;
            out.push({ at_ms: s.startMs, bpm });
        }
        return out;
    }

    // The beats for a player or the preview: their times, and which of them
    // start a bar and a phrase. { beats: [ms], downbeats: [ms], phrases: [ms] }.
    function beatMap(analysis) {
        const beats = analysis.beats || [];
        return {
            beats: beats.map(b => b.ms),
            downbeats: beats.filter(b => b.downbeat).map(b => b.ms),
            phrases: beats.filter(b => b.phraseStart).map(b => b.ms),
        };
    }

    // A short dip just before a moment: the music cutting out for a breath
    // before the next song or section lands. Looks back up to `lookMs` for
    // the quietest point; it is a dip when it is `dipDb` under the level
    // before it and the moment comes back up by as much. The dip starts
    // where the level first fell 3 dB under that level before. Returns
    // { startMs, db } (db: how far it fell) or null.
    function dipBefore(level, B, ms, opts = {}) {
        const look = Math.round((opts.lookMs || 6000) / B), dipDb = opts.dipDb || 8;
        const i = Math.round(ms / B), n = level.length;
        if (i - look < 1 || i >= n) return null;
        let jmin = i - 1;
        for (let j = i - look; j < i; j++) if (level[j] < level[jmin]) jmin = j;
        // The level before: over 3 s, ending where it is still near it.
        let k = jmin;
        const w = Math.round(3000 / B);
        let ref = -Infinity, found = false;
        for (; k > Math.max(0, i - look); k--) {
            ref = meanRange(level, Math.max(0, k - w), k);
            if (level[k] >= ref - 3) { found = true; break; }
        }
        // Still quiet `lookMs` back: a quiet passage, not a short dip.
        if (!found) return null;
        const after = meanRange(level, i, Math.min(n, i + Math.round(2000 / B)));
        const fell = ref - level[jmin];
        if (fell < dipDb || after - level[jmin] < dipDb) return null;
        const startMs = Math.round((k + 1) * B);
        if (ms - startMs < 500) return null;
        return { startMs, db: Math.round(-fell * 10) / 10 };
    }

    /* ── tidying the loudness events ── */

    // A choppy passage reads as a run of drops and pull-backs a few seconds
    // apart. Three or more within `windowMs` of each other collapse into the
    // biggest, which says how many it stands for and over what span.
    function mergeBursts(sections, opts = {}) {
        const windowMs = opts.windowMs || 15000;
        const events = sections.drops.map(e => ({ e, kind: 'drop' })).concat(sections.pullbacks.map(e => ({ e, kind: 'pullback' })))
            .sort((a, b) => a.e.ms - b.e.ms);
        const keep = new Set();
        let run = [];
        const flush = () => {
            if (run.length >= 3) {
                const big = run.reduce((m, x) => (Math.abs(x.e.db) > Math.abs(m.e.db) ? x : m));
                big.e.burst = { startMs: run[0].e.ms, endMs: run[run.length - 1].e.ms, count: run.length };
                keep.add(big.e);
            } else run.forEach(x => keep.add(x.e));
            run = [];
        };
        for (const x of events) {
            if (run.length && x.e.ms - run[run.length - 1].e.ms > windowMs) flush();
            run.push(x);
        }
        flush();
        sections.drops = sections.drops.filter(e => keep.has(e));
        sections.pullbacks = sections.pullbacks.filter(e => keep.has(e));
        // Overlapping builds: the bigger climb wins. One that picks up again
        // within 3 s of the last (a short dip, no drop between) continues it.
        const builds = sections.builds.slice().sort((a, b) => b.db - a.db);
        const kept = [];
        for (const b of builds) if (!kept.some(k => b.startMs < k.endMs && k.startMs < b.endMs)) kept.push(b);
        kept.sort((a, b) => a.startMs - b.startMs);
        const joined = [];
        for (const b of kept) {
            const last = joined[joined.length - 1];
            if (last && b.startMs - last.endMs <= 3000 && !sections.drops.some(d => d.ms >= last.endMs - 500 && d.ms <= b.startMs + 500)) {
                last.endMs = b.endMs; last.db = Math.max(last.db, b.db); last.riser = last.riser && b.riser;
            } else joined.push({ ...b });
        }
        sections.builds = joined;
        return sections;
    }

    // The fade at the end of a track reads as a pull-back: move it out to
    // `ending` (not suggested, but shown) when it is in the last 20 s (or
    // the last tenth) and falls to near silence: 20 dB under the track's
    // typical level, or below -40 dB.
    function splitEnding(sections, durationMs, level, typicalDb) {
        let ending = null;
        sections.pullbacks = sections.pullbacks.filter(p => {
            const after = level(Math.min(durationMs - 500, p.ms + 3000));
            const late = (p.ms >= durationMs - 20000 || p.ms >= durationMs * 0.9) && (after < -40 || after < typicalDb - 20);
            if (late && (!ending || p.ms < ending.ms)) ending = p;
            return !late;
        });
        return ending;
    }

    /* ── everything ── */

    /* ── beats, bars and phrases ── */

    // Beats through the stretches with a tempo: one chain through each run
    // of neighbouring stretches at similar tempos (each frame at its
    // stretch's period), so a tempo change doesn't start the count again
    // with an odd gap or a doubled beat at the seam. Where the tempo jumps,
    // the next stretch is tracked on its own, its first beat at least half a
    // beat after the last. [{ ms, section }] (section: index in secs).
    function trackSectionBeats(curve, hopMs, secs, opts = {}) {
        const out = [];
        for (let i = 0; i < secs.length;) {
            if (!secs[i].periodMs) { i++; continue; }
            let j = i;
            // Joined when the tempo moves by less than `joinRatio` (a drift,
            // a push); a bigger change is a new piece, counted afresh.
            const ratio = opts.joinRatio || 1.3;
            const near = (x, y) => Math.max(x, y) / Math.min(x, y) <= ratio;
            while (j + 1 < secs.length && secs[j + 1].periodMs && secs[j + 1].startMs <= secs[j].endMs + hopMs
                && near(secs[j + 1].periodMs, secs[j].periodMs)) j++;
            const a = Math.max(0, Math.round(secs[i].startMs / hopMs));
            const b = Math.min(curve.length, Math.round(secs[j].endMs / hopMs));
            if (b - a >= 4) {
                const periods = new Float32Array(b - a);
                let k = i;
                for (let f = 0; f < b - a; f++) {
                    const ms = (a + f) * hopMs;
                    while (k < j && ms >= secs[k].endMs) k++;
                    periods[f] = secs[k].periodMs;
                }
                let k2 = i;
                for (const ms of trackBeats(curve.subarray(a, b), hopMs, periods, opts)) {
                    const at = Math.round(ms + a * hopMs);
                    while (k2 < j && at >= secs[k2].endMs) k2++;
                    if (out.length && at - out[out.length - 1].ms < secs[k2].periodMs * 0.5) continue;
                    out.push({ ms: at, section: k2 });
                }
            }
            i = j + 1;
        }
        return out;
    }

    function zscores(arr) {
        const n = arr.length;
        if (!n) return arr;
        let m = 0; for (const v of arr) m += v; m /= n;
        let q = 0; for (const v of arr) q += (v - m) * (v - m);
        const sd = Math.sqrt(q / n) || 1;
        return arr.map(v => (v - m) / sd);
    }

    // Per beat: how hard the low band hits on it (kick, bass note) and how
    // much the sound's colour (octave-band shape, a coarse stand-in for the
    // harmony) differs between the two beats after it and the two before.
    // Bars start where both tend to be strongest.
    function beatAccents(beats, env) {
        const hop = env.hopMs;
        const low = env.flux ? env.flux.low : onsetNovelty(env);
        const w = Math.max(1, Math.round(30 / hop));
        const lowAt = beats.map((b) => {
            const i = Math.round(b.ms / hop);
            let v = 0;
            for (let j = i - w; j <= i + w; j++) if (j >= 0 && j < low.length && low[j] > v) v = low[j];
            return v;
        });
        let change = beats.map(() => 0);
        const tb = env.timbre;
        if (tb && tb.power && tb.power.length) {
            const K = tb.k, nB = tb.power.length / K, B = tb.blockMs;
            const shape = (a, b) => {
                const v = new Float64Array(K);
                const i0 = Math.max(0, Math.floor(a / B)), i1 = Math.min(nB, Math.max(i0 + 1, Math.floor(b / B)));
                for (let i = i0; i < i1; i++) for (let k = 0; k < K; k++) v[k] += tb.power[i * K + k];
                let m = 0;
                for (let k = 0; k < K; k++) { v[k] = Math.log10(v[k] / Math.max(1, i1 - i0) + 1e-10); m += v[k]; }
                m /= K;
                for (let k = 0; k < K; k++) v[k] -= m;
                return v;
            };
            change = beats.map((b, k) => {
                if (k < 2 || k + 2 >= beats.length) return 0;
                const x = shape(beats[k - 2].ms, b.ms), y = shape(b.ms, beats[k + 2].ms);
                let d = 0;
                for (let i = 0; i < K; i++) d += (x[i] - y[i]) * (x[i] - y[i]);
                return Math.sqrt(d);
            });
        }
        return { low: lowAt, change };
    }

    // Which beat of four starts the bar in a run of beats: the position whose
    // beats carry the most accent (weighted low band and colour change).
    // Returns { phase, strength } (strength: how far the best stands above
    // the mean of the four, in standard deviations of the accent).
    function barPhase(accents, from, to, opts = {}) {
        const wl = opts.low != null ? opts.low : 1, wc = opts.change != null ? opts.change : 1;
        const zl = zscores(accents.low.slice(from, to)), zc = zscores(accents.change.slice(from, to));
        const sum = [0, 0, 0, 0], cnt = [0, 0, 0, 0];
        for (let k = 0; k < to - from; k++) { sum[k % 4] += wl * zl[k] + wc * zc[k]; cnt[k % 4]++; }
        const mean4 = sum.map((v, i) => (cnt[i] ? v / cnt[i] : -Infinity));
        let phase = 0;
        for (let i = 1; i < 4; i++) if (mean4[i] > mean4[phase]) phase = i;
        const avg = mean4.reduce((x, y) => x + y, 0) / 4;
        return { phase: (from + phase) % 4, strength: Math.round((mean4[phase] - avg) * 100) / 100 };
    }

    // Bars and phrases on the beats (4/4 assumed). Each tempo stretch gets
    // its own bar phase from the accents. Phrases are four bars, counted
    // from the start of a stretch and started again at a section moment
    // (drop, pull-back or change) that lands on a beat, where the new
    // section's first bar begins. Adds bar, beatInBar, downbeat, phrase and
    // phraseStart to each beat; returns { downbeats, phrases }.
    function barsAndPhrases(beats, env, secs, opts = {}) {
        const barsPer = opts.phraseBars || 4;
        const accents = beatAccents(beats, env);
        // Bar phase per stretch (beats grouped by section).
        let i = 0;
        while (i < beats.length) {
            let j = i;
            while (j + 1 < beats.length && beats[j + 1].section === beats[i].section) j++;
            const ph = j - i + 1 >= 8 ? barPhase(accents, i, j + 1, opts).phase : i % 4;
            for (let k = i; k <= j; k++) beats[k].beatInBar = (((k - ph) % 4) + 4) % 4;
            i = j + 1;
        }
        // Section moments restart the bar and phrase count on their beat.
        const restarts = new Set();
        for (const ms of opts.restartAt || []) {
            let lo = 0, hi = beats.length - 1;
            while (lo < hi) { const mid = (lo + hi) >> 1; if (beats[mid].ms < ms) lo = mid + 1; else hi = mid; }
            for (const k of [lo - 1, lo]) {
                if (k < 0 || k >= beats.length) continue;
                const P = (secs[beats[k].section] || {}).periodMs || 500;
                if (Math.abs(beats[k].ms - ms) <= P / 4) { restarts.add(k); break; }
            }
        }
        let bar = -1, inPhrase = 0, phrase = -1, startPending = true;
        const downbeats = [], phrases = [];
        for (let k = 0; k < beats.length; k++) {
            const b = beats[k];
            // A gap (a stretch without a beat between) starts a new run.
            const newRun = k === 0 || b.ms - beats[k - 1].ms > 2.5 * ((secs[b.section] || {}).periodMs || 500);
            if (restarts.has(k) && b.beatInBar !== 0) {
                // Shift this stretch's bars so the moment's beat is a one.
                const shift = b.beatInBar;
                for (let m = k; m < beats.length && beats[m].section === b.section; m++) beats[m].beatInBar = (((beats[m].beatInBar - shift) % 4) + 4) % 4;
            }
            // A new run or stretch starts a phrase at its first bar.
            if (newRun || b.section !== beats[k - 1].section) startPending = true;
            if (b.beatInBar === 0) {
                bar++;
                if (startPending || restarts.has(k) || inPhrase >= barsPer) {
                    startPending = false;
                    phrase++;
                    inPhrase = 0;
                    phrases.push({ startMs: b.ms, endMs: b.ms, bars: 0, index: phrase });
                }
                inPhrase++;
                downbeats.push(b.ms);
            }
            b.bar = Math.max(0, bar);
            b.barInPhrase = Math.max(0, inPhrase - 1);
            b.downbeat = b.beatInBar === 0;
            b.phrase = Math.max(0, phrase);
            b.phraseStart = b.downbeat && phrases.length > 0 && phrases[phrases.length - 1].startMs === b.ms;
            if (phrases.length) {
                const p = phrases[phrases.length - 1];
                p.endMs = k + 1 < beats.length ? beats[k + 1].ms : b.ms;
                p.bars = inPhrase;
            }
        }
        return { downbeats, phrases };
    }

    function analyse(env, opts = {}) {
        const durationMs = Math.round(env.rms.length * env.hopMs);
        const novelty = onsetNovelty(env);
        const onsets = pickOnsets(novelty, env.hopMs, opts.onsets);
        // Tempo leans on the kick, which carries the beat in most music.
        let tempoCurve = novelty;
        if (env.flux) { tempoCurve = new Float32Array(novelty.length); for (let i = 0; i < novelty.length; i++) tempoCurve[i] = novelty[i] + env.flux.low[i]; }
        // The whole track's tempo (kept for older callers); the beats come
        // from the tempo of each section, below.
        const tempo = estimateTempo(tempoCurve, env.hopMs, opts.tempo);
        const bandOnsets = env.flux ? {
            low: pickOnsets(env.flux.low, env.hopMs, opts.onsets),
            mid: pickOnsets(env.flux.mid, env.hopMs, opts.onsets),
            high: pickOnsets(env.flux.high, env.hopMs, opts.onsets),
        } : null;
        // Slow loudness (2 s), for the ending and for keeping beat cues to loud parts.
        const blk = reblock(env.rms, env.hopMs, 100);
        const slow = movingAverage(blk.rms, Math.round(2000 / blk.blockMs));
        const loudAt = (ms) => toDb(slow[Math.min(slow.length - 1, Math.max(0, Math.round(ms / blk.blockMs)))] || 0);
        const med = median(Array.from(slow).map(toDb));
        const sections = mergeBursts(findSections(env, opts.sections), opts.bursts);
        const ending = splitEnding(sections, durationMs, loudAt, med);
        const strongestOnset = (ms, within) => {
            let best = null;
            for (const o of onsets) if (Math.abs(o.ms - ms) <= within && (!best || o.strength > best.strength)) best = o;
            return best;
        };
        // Sections work in 100 ms blocks; land each drop on the strongest
        // onset near it, which is where the hit actually is.
        for (const d of sections.drops) {
            const best = strongestOnset(d.ms, 400);
            if (!best) continue;
            // A build that ran up to this drop still does.
            for (const b of sections.builds) if (b.endMs < d.ms && d.ms - b.endMs <= 1000) b.endMs = Math.max(b.startMs, best.ms - 50);
            d.ms = best.ms;
        }
        // Section changes in the sound. One within 3 s of a drop, pull-back or
        // build is that moment already; the rest are changes at a steadier
        // level (strings coming in, the music switching).
        const ch = findChanges(env, opts.changes);
        const describeAt = (ms) => describeChange(ch.feat, Math.round(ms / ch.blockMs));
        // Sweeps: the sound brightening by an octave or more over 6 s or
        // longer at a steady level (a filter opening, a line climbing). A
        // build in all but loudness, so it is offered as one.
        if (ch.feat.raw.octave) {
            const B = ch.blockMs;
            // In "dB" units for findRises: 6 per octave.
            const oct = Float32Array.from(ch.feat.raw.octave, v => v * 6);
            const O2 = movingAverage(oct, Math.round(2000 / B)), O05 = movingAverage(oct, Math.round(500 / B));
            const dropIdx = sections.drops.map(d => Math.round(d.ms / B));
            const L = ch.feat.raw.level;
            for (const r of findRises(O2, O05, B, dropIdx, { buildDb: 6, tolDb: 3, minBuildMs: 6000 })) {
                const startMs = Math.round(r.start * B), endMs = Math.round(r.end * B);
                if (Math.abs(meanRange(L, r.end - 20, r.end) - meanRange(L, r.start, r.start + 20)) > 4) continue;
                if (sections.builds.some(b => startMs < b.endMs && b.startMs < endMs)) continue;
                sections.builds.push({ startMs, endMs, db: Math.round(r.rise / 6 * 10) / 10, riser: false, sweep: true });
            }
            sections.builds.sort((a, b) => a.startMs - b.startMs);
        }
        for (const e of sections.drops.concat(sections.pullbacks)) e.what = describeAt(e.ms).label;
        for (const b of sections.builds) b.what = describeAt(b.endMs).label;
        const taken = sections.drops.concat(sections.pullbacks).map(e => e.ms)
            .concat(sections.builds.flatMap(b => [b.startMs, b.endMs]));
        const fadeFrom = ending ? ending.ms - 3000 : durationMs - 10000;
        const changes = ch.changes.filter(c => c.ms < fadeFrom && !taken.some(t => Math.abs(t - c.ms) <= 3000));
        for (const c of changes) {
            const best = strongestOnset(c.ms, 300);
            if (best) c.ms = best.ms;
        }
        // The dip before a drop or change, where a hand-placed switch often
        // goes (the old song stops, then the new one lands): offered as an
        // alternative place to land and to snap to.
        const dipLevel = movingAverage(ch.feat.raw.level, 3);
        for (const e of sections.drops.concat(changes)) {
            const dip = dipBefore(dipLevel, ch.blockMs, e.ms);
            if (dip) e.dip = dip;
        }
        // Tempo per section: cut at the strongest section moments, estimate
        // each stretch, and track its beats with its own period.
        const cuts = sections.drops.concat(sections.pullbacks).map(e => ({ ms: e.ms, strength: Math.abs(e.db) / 6 }))
            .concat(changes.map(c => ({ ms: c.ms, strength: c.score / CHANGE_SENSITIVITY.medium.min })));
        const tSecs = durationMs >= 4000 ? tempoSections(tempoCurve, env.hopMs, cuts, opts.tempo) : [];
        const beats = trackSectionBeats(tempoCurve, env.hopMs, tSecs, opts.beats)
            .map((x, index) => ({ ms: x.ms, index, section: x.section, loud: loudAt(x.ms) >= med }));
        // Each stretch's tempo as its beats actually run (a least-squares
        // fit), for the tempo map: the estimate alone can be a little off
        // (joined stretches take a weighted mean), and anything running at
        // the map's tempo slides off the beats by that much a minute.
        for (let k = 0; k < tSecs.length; k++) {
            const bs = beats.filter(b => b.section === k).map(b => b.ms);
            if (bs.length < 8) continue;
            const n = bs.length, mx = (n - 1) / 2, my = bs.reduce((x, y) => x + y, 0) / n;
            let sxy = 0, sxx = 0;
            for (let i = 0; i < n; i++) { sxy += (i - mx) * (bs[i] - my); sxx += (i - mx) * (i - mx); }
            if (sxy > 0) tSecs[k].beatBpm = Math.round((60000 / (sxy / sxx)) * 100) / 100;
        }
        const barOpts = opts.bars || {};
        const meter = barsAndPhrases(beats, env, tSecs, {
            ...barOpts,
            restartAt: barOpts.restart === false ? [] : sections.drops.concat(sections.pullbacks, changes).map(e => e.ms),
        });
        return {
            durationMs,
            hopMs: env.hopMs,
            fine: !!env.flux,
            tempo,
            tempoSections: tSecs,
            beats,
            downbeats: meter.downbeats,
            phrases: meter.phrases,
            onsets,
            bandOnsets,
            ...sections,
            changes,
            ending,
            novelty: { blockMs: ch.blockMs, values: ch.novelty },
        };
    }


    /* ── snap to a hint ── */

    // The strongest section moment near an approximate time ("about
    // 11:25"): a drop, pull-back, change, a build's start or peak, or the
    // start of a dip just before a drop or change (kind 'dip'), weighed by
    // its size and by how far it is from the hint. Failing those, the
    // biggest bump in the novelty curve (kind 'novelty'), then the
    // strongest onset (kind 'hit'). Returns { ms, kind, what, distanceMs }
    // or null.
    function snapToHint(analysis, hintMs, opts = {}) {
        const windowMs = opts.windowMs || 6000;
        const cands = [];
        const add = (ms, kind, strength, what) => { if (ms != null && Math.abs(ms - hintMs) <= windowMs) cands.push({ ms, kind, strength, what: what || '' }); };
        for (const d of analysis.drops || []) add(d.ms, 'drop', Math.abs(d.db) / 6, d.what);
        for (const p of analysis.pullbacks || []) add(p.ms, 'pullback', Math.abs(p.db) / 6, p.what);
        for (const c of analysis.changes || []) add(c.ms, 'change', c.score / CHANGE_SENSITIVITY.medium.min, c.what);
        // Where the music cuts out just before a drop or change: about as
        // strong as the moment it leads to.
        for (const d of analysis.drops || []) if (d.dip) add(d.dip.startMs, 'dip', Math.abs(d.db) / 6 * 0.95, 'the music cuts out before a drop');
        for (const c of analysis.changes || []) if (c.dip) add(c.dip.startMs, 'dip', c.score / CHANGE_SENSITIVITY.medium.min * 0.95, 'the music cuts out before a change');
        for (const b of analysis.builds || []) {
            add(b.startMs, 'build', Math.abs(b.db) / 6 * 0.8, 'a build starts');
            add(b.endMs, 'build-end', Math.abs(b.db) / 6 * 0.8, 'a build peaks');
        }
        if (analysis.ending) add(analysis.ending.ms, 'ending', Math.abs(analysis.ending.db) / 6 * 0.5, 'the ending');
        const weigh = (c) => c.strength * (1 - 0.5 * Math.pow((c.ms - hintMs) / windowMs, 2));
        let best = null;
        for (const c of cands) if (!best || weigh(c) > weigh(best)) best = c;
        if (!best) {
            const nov = analysis.novelty;
            if (nov && nov.values && nov.values.length) {
                const B = nov.blockMs, t0 = nov.startMs || 0;
                const a = Math.max(0, Math.round((hintMs - t0 - windowMs) / B)), b = Math.min(nov.values.length - 1, Math.round((hintMs - t0 + windowMs) / B));
                // Only a real bump: the highest point within 1 s either side,
                // not a slope running out of the window.
                const r = Math.max(1, Math.round(1000 / B)), v = nov.values;
                let bi = -1, bv = 0;
                for (let i = a; i <= b; i++) {
                    if (v[i] <= bv) continue;
                    let peak = true;
                    for (let j = Math.max(0, i - r); j <= Math.min(v.length - 1, i + r); j++) if (v[j] > v[i]) { peak = false; break; }
                    if (peak) { bv = v[i]; bi = i; }
                }
                if (bi >= 0 && bv >= (opts.minNovelty || 0.5)) best = { ms: Math.round(t0 + bi * B), kind: 'novelty', strength: bv, what: '' };
            }
        }
        if (!best) {
            for (const o of analysis.onsets || []) {
                if (Math.abs(o.ms - hintMs) <= Math.min(windowMs, 1500) && (!best || o.strength > best.strength)) best = { ms: o.ms, kind: 'hit', strength: o.strength, what: 'a hit' };
            }
        }
        if (!best) return null;
        return { ms: Math.round(best.ms), kind: best.kind, what: best.what, distanceMs: Math.round(best.ms - hintMs) };
    }

    /* ── a song that starts later than the timeline ── */

    // The analysis of a song moved onto a timeline where the song starts at
    // offsetMs: every moment (ms, startMs, endMs, phaseMs, the downbeats,
    // where the novelty curve starts) and the length move by offsetMs, so
    // suggestions, snapping, Ask AI and the preview's beats all come out in
    // timeline time. Spans (hopMs, blockMs, periodMs…) stay. A copy: the
    // analysis itself is left as it is.
    const SHIFT_KEYS = new Set(['ms', 'startMs', 'endMs', 'phaseMs']);
    function shiftAnalysis(analysis, offsetMs) {
        const off = Math.round(offsetMs) || 0;
        if (!analysis || !off) return analysis;
        const walk = (v) => {
            if (Array.isArray(v)) return v.map(walk);
            if (!v || typeof v !== 'object' || ArrayBuffer.isView(v)) return v;
            const out = {};
            for (const [k, x] of Object.entries(v)) {
                out[k] = SHIFT_KEYS.has(k) && typeof x === 'number' ? x + off : walk(x);
            }
            return out;
        };
        const out = walk(analysis);
        out.durationMs = (analysis.durationMs || 0) + off;
        out.downbeats = (analysis.downbeats || []).map(ms => ms + off);
        if (out.novelty) out.novelty = { ...out.novelty, startMs: (analysis.novelty.startMs || 0) + off };
        out.offsetMs = (analysis.offsetMs || 0) + off;
        return out;
    }

    /* ── song context around a moment ── */

    // What the music does around `ms`, for Ask AI on a cue: the tempo there,
    // where it sits (inside a build, just after a drop…) and the section
    // moments within `windowMs`, nearest first (at most `max`). Plain data,
    // ready to send to the server.
    function songContextAt(analysis, ms, opts = {}) {
        const windowMs = opts.windowMs || 20000, max = opts.max || 12;
        const moments = [];
        const add = (kind, at, extra) => { if (at != null && Math.abs(at - ms) <= windowMs) moments.push({ kind, at_ms: Math.round(at), ...extra }); };
        for (const d of analysis.drops || []) add('drop', d.ms, { what: d.what || '', db: d.db });
        for (const p of analysis.pullbacks || []) add('pullback', p.ms, { what: p.what || '', db: p.db });
        for (const c of analysis.changes || []) add('change', c.ms, { what: c.what || '' });
        for (const b of analysis.builds || []) {
            if (Math.abs(b.startMs - ms) <= windowMs || Math.abs(b.endMs - ms) <= windowMs || (b.startMs <= ms && ms <= b.endMs)) {
                moments.push({ kind: 'build', at_ms: Math.round(b.startMs), end_ms: Math.round(b.endMs), what: b.what || '', db: b.db });
            }
        }
        if (analysis.ending) add('ending', analysis.ending.ms, { db: analysis.ending.db });
        const dist = (m) => (m.end_ms != null && m.at_ms <= ms && ms <= m.end_ms) ? 0 : Math.abs(m.at_ms - ms);
        moments.sort((a, b) => dist(a) - dist(b) || a.at_ms - b.at_ms);
        const words = { drop: 'a drop', pullback: 'a pull-back', change: 'a change in the sound', ending: 'the ending' };
        let section = null;
        const inBuild = (analysis.builds || []).find(b => b.startMs <= ms && ms < b.endMs);
        if (inBuild) section = 'inside a build';
        else if (analysis.ending && ms >= analysis.ending.ms) section = 'the ending';
        else {
            const prev = moments.filter(m => m.kind !== 'build' && m.at_ms <= ms).sort((a, b) => b.at_ms - a.at_ms)[0];
            const next = moments.filter(m => m.kind !== 'build' && m.at_ms > ms).sort((a, b) => a.at_ms - b.at_ms)[0];
            if (next && next.at_ms - ms <= 1500) section = `just before ${words[next.kind]}`;
            else if (prev && ms - prev.at_ms <= 4000) section = `just after ${words[prev.kind]}`;
        }
        const out = { tempo_bpm: tempoAt(analysis, ms), duration_ms: analysis.durationMs || null, moments: moments.slice(0, max) };
        if (section) out.section = section;
        return out;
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
            drop: { layers: [{ type: 'scene', value: '', fade_ms: 0 }], land: 'hit' },
            pullback: { layers: [{ type: 'scene', value: '', fade_ms: 2000 }] },
            build: { layers: [{ type: 'scene', value: '' }] },
            change: { layers: [{ type: 'scene', value: '', fade_ms: 1000 }], sensitivity: 'medium', land: 'hit' },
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

    // Layer types that can aim at one fixture group (`target`: a group
    // name; empty = every light). The others act on the whole rig.
    const TARGETED_TYPES = ['strobe', 'intensity'];

    // One layer at one moment → the cues it adds (or null if it isn't set
    // up yet). `spanMs` is the build length: fades, strobes and timed
    // effects then last the whole build. A strobe or intensity layer with a
    // `target` group gives its cues `groups: [target]`; without one they go
    // to every light.
    function cuesForLayer(layer, atMs, spanMs) {
        const cues = untargetedCuesForLayer(layer, atMs, spanMs);
        const target = typeof layer.target === 'string' ? layer.target.trim() : '';
        if (!cues || !target || !TARGETED_TYPES.includes(layer.type)) return cues;
        return cues.map(c => ({ ...c, groups: [target] }));
    }

    function untargetedCuesForLayer(layer, atMs, spanMs) {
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
                // Lights with no strobe channel flash their dimmer (app.py).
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
    // Is beat *b* on the level picked by `every`: 1 every beat, 2 the
    // bar's 1 and 3, 4 the bar's first beat, 8 every other bar (from the
    // phrase's start), 16 the first beat of each phrase. Beats without bar
    // numbers (older analyses) count by index, with 4 the downbeat flag.
    function onLevel(b, every) {
        if (every <= 1) return true;
        if (b.beatInBar == null) return every === 4 ? !!b.downbeat : b.index % every === 0;
        if (every === 2) return b.beatInBar % 2 === 0;
        if (every === 4) return b.beatInBar === 0;
        if (every === 8) return b.beatInBar === 0 && (b.barInPhrase || 0) % 2 === 0;
        return !!b.phraseStart;
    }

    function proposeCues(analysis, mapping, opts = {}) {
        const m = normalizeMapping(mapping);
        const maxCues = opts.maxSuggestions || 400;
        const moments = {};
        for (const k of KINDS) moments[k] = [];

        // A drop or change lands on its hit, or (land: 'dip') where the
        // music cuts out just before it, when it does.
        const landAt = (kind, e) => (m[kind] && m[kind].land === 'dip' && e.dip ? e.dip.startMs : e.ms);
        for (const d of analysis.drops || []) moments.drop.push({ at: landAt('drop', d), info: d });
        for (const p of analysis.pullbacks || []) moments.pullback.push({ at: p.ms, info: p });
        for (const b of analysis.builds || []) moments.build.push({ at: b.startMs, end: b.endMs, info: b });
        for (const c of pickChanges(analysis, m.change && m.change.sensitivity)) moments.change.push({ at: landAt('change', c), info: c });
        for (const k of ['drop', 'change']) moments[k].sort((a, b) => a.at - b.at);

        const beatMs = (analysis.beats || []).map(b => b.ms);
        // Beats come only from sections with a steady tempo; an analysis
        // from before tempo sections has one tempo with its confidence.
        const tempoOk = analysis.tempoSections ? beatMs.length > 0 : (analysis.tempo && analysis.tempo.confidence >= 0.1);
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
            if (!onLevel(b, every)) return;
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
                if ((kind === 'pullback' || kind === 'change') && sectionTimes.some(t => Math.abs(t - mo.at) < 1000)) continue;
                if (POINT_KINDS.includes(kind) && sectionTimes.some(t => Math.abs(t - mo.at) < 500)) continue;
                if (kind === 'beat' && (sectionTimes.concat(hitTimes)).some(t => Math.abs(t - mo.at) < 150)) continue;
                const span = kind === 'build' ? mo.end - mo.at : null;
                const cues = cuesFor(map, mo.at, span);
                if (!cues) continue;
                if (SECTION_KINDS.includes(kind)) sectionTimes.push(mo.at);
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
        SECTION_KINDS,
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
        findChanges,
        pickChanges,
        CHANGE_SENSITIVITY,
        tempoSections,
        tempoAt,
        tempoMap,
        beatMap,
        shiftAnalysis,
        onLevel,
        trackSectionBeats,
        sectionTempo,
        beatAccents,
        barPhase,
        barsAndPhrases,
        snapToHint,
        songContextAt,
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
        _mergeBursts: mergeBursts,
        _sectionTempo: sectionTempo,
        _dipBefore: dipBefore,
    };
});
