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
 * Pipeline:
 *   envelopeFromChannels / envelopeFromPeaks  → { hopMs, rms, hp }
 *   onsetNovelty(env)                          → energy-rise curve
 *   pickOnsets(novelty, hopMs)                 → [{ ms, strength }]
 *   estimateTempo(novelty, hopMs)              → { bpm, periodMs, phaseMs, confidence }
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

    const KINDS = ['drop', 'pullback', 'build', 'hit', 'beat'];

    /* ── envelopes ── */

    // Loudness (RMS) and a crude high-pass RMS (first difference of the
    // mono mix) per hop. The high-pass band reacts to drums and attacks
    // more than to sustained bass, which makes onsets easier to see.
    function envelopeFromChannels(channels, sampleRate, hopMs = 10) {
        if (!channels || !channels.length || !(sampleRate > 0)) return { hopMs, rms: new Float32Array(0), hp: new Float32Array(0) };
        const per = Math.max(1, Math.round(sampleRate * hopMs / 1000));
        const len = channels[0].length;
        const n = Math.ceil(len / per);
        const rms = new Float32Array(n), hp = new Float32Array(n);
        const nc = channels.length;
        let prev = 0;
        for (let f = 0; f < n; f++) {
            const start = f * per, end = Math.min(len, start + per);
            let s = 0, sh = 0;
            for (let i = start; i < end; i++) {
                let v = 0;
                for (let c = 0; c < nc; c++) v += channels[c][i];
                v /= nc;
                const d = v - prev;
                prev = v;
                s += v * v; sh += d * d;
            }
            const cnt = Math.max(1, end - start);
            rms[f] = Math.sqrt(s / cnt);
            hp[f] = Math.sqrt(sh / cnt);
        }
        return { hopMs: len ? (per * 1000) / sampleRate : hopMs, rms, hp };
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
        return { hopMs: resolutionMs || 50, rms, hp: null };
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

    // Half-wave rectified rise in (compressed) energy against ~20 ms back.
    function onsetNovelty(env) {
        const n = env.rms.length, out = new Float32Array(n);
        const lag = Math.max(1, Math.round(20 / env.hopMs));
        for (let t = lag; t < n; t++) {
            let v = Math.max(0, compress(env.rms[t]) - compress(env.rms[t - lag]));
            if (env.hp) v = 0.5 * v + Math.max(0, compress(env.hp[t]) - compress(env.hp[t - lag]));
            out[t] = v;
        }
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

    /* ── tempo ── */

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
        const acs = new Map();
        for (let lag = minLag; lag <= maxLag; lag++) {
            let s = 0;
            for (let i = lag; i < n; i++) s += x[i] * x[i - lag];
            s /= ac0;
            acs.set(lag, s);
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

    /* ── sections: builds, drops, pull-backs ── */

    // Re-bucket an envelope's RMS to `blockMs` blocks (energy mean).
    function reblock(env, blockMs) {
        const ratio = Math.max(1, Math.round(blockMs / env.hopMs));
        const n = Math.ceil(env.rms.length / ratio);
        const out = new Float32Array(n);
        for (let b = 0; b < n; b++) {
            let s = 0, c = 0;
            for (let i = b * ratio; i < Math.min(env.rms.length, (b + 1) * ratio); i++) { s += env.rms[i] * env.rms[i]; c++; }
            out[b] = Math.sqrt(s / Math.max(1, c));
        }
        return { blockMs: ratio * env.hopMs, rms: out };
    }

    function meanRange(arr, a, b) {
        a = Math.max(0, a); b = Math.min(arr.length, b);
        if (b <= a) return NaN;
        let s = 0;
        for (let i = a; i < b; i++) s += arr[i];
        return s / (b - a);
    }

    function findSections(env, opts = {}) {
        const dropDb = opts.dropDb || 6;           // sudden change, dB
        const buildDb = opts.buildDb || 6;         // total rise of a build, dB
        const minBuildMs = opts.minBuildMs || 4000;
        const minGapMs = opts.minGapMs || 8000;    // between drops (or pull-backs)
        const windowMs = opts.windowMs || 3000;    // before/after comparison
        const blk = reblock(env, 100);
        const B = blk.blockMs, n = blk.rms.length;
        const out = { drops: [], pullbacks: [], builds: [] };
        if (n * B < 2 * windowMs) return out;
        const L05 = Array.from(movingAverage(blk.rms, Math.round(500 / B))).map(toDb);
        const L2 = Array.from(movingAverage(blk.rms, Math.round(2000 / B))).map(toDb);
        const W = Math.max(2, Math.round(windowMs / B));
        const ws = Math.max(1, Math.round(500 / B));
        const med = median(L05);

        // Change score: mean loudness after minus before.
        const d = new Float32Array(n).fill(0);
        for (let i = W; i <= n - W; i++) d[i] = meanRange(L05, i, i + W) - meanRange(L05, i - W, i);
        // Short-scale jump, for telling a drop from a steep build.
        const jumpAt = (i) => meanRange(L05, i, i + ws) - meanRange(L05, i - ws, i);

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
            if (bj >= dropDb * 0.5 && after >= med) out.drops.push({ ms: bi * B, db: Math.round(d[i] * 10) / 10 });
        }
        for (const i of pickExtrema(-1, dropDb)) {
            let bi = i, bj = Infinity;
            for (let j = Math.max(ws, i - 10); j <= Math.min(n - ws, i + 10); j++) {
                const v = jumpAt(j);
                if (v < bj) { bj = v; bi = j; }
            }
            out.pullbacks.push({ ms: bi * B, db: Math.round(d[i] * 10) / 10, abrupt: bj <= -dropDb * 0.5 });
        }

        // Builds: runs where the slow loudness keeps climbing (never more
        // than tolDb under its running peak), ended early by a drop.
        const tolDb = opts.tolDb || 1.5;
        const dropIdx = out.drops.map(x => Math.round(x.ms / B));
        let i = 0;
        while (i < n - 1) {
            let peak = L2[i], peakAt = i, low = L2[i], lowAt = i, j = i + 1;
            for (; j < n; j++) {
                if (L2[j] < peak - tolDb) break;
                if (L2[j] > peak) { peak = L2[j]; peakAt = j; }
                if (L2[j] < low && j < peakAt) { low = L2[j]; lowAt = j; }
            }
            // The build starts where it leaves the quiet part: the last
            // point before the peak within 1 dB of the quietest one.
            let start = lowAt;
            for (let q = i; q < peakAt; q++) if (L2[q] < L2[start]) start = q;
            const floorDb = L2[start] + 1;
            for (let q = peakAt - 1; q > start; q--) if (L2[q] <= floorDb) { start = q; break; }
            let end = peakAt;
            const cut = dropIdx.find(x => x > start && x <= end + Math.round(1000 / B));
            if (cut != null) end = cut - 1;
            const sec = Math.round(1000 / B);
            if ((end - start) * B >= minBuildMs) {
                const rise = meanRange(L05, end - sec, end) - meanRange(L05, start, start + sec);
                const lastJump = L05[end] - L05[Math.max(start, end - sec)];
                if (rise >= buildDb && lastJump <= rise * 0.5) {
                    out.builds.push({ startMs: start * B, endMs: end * B, db: Math.round(rise * 10) / 10 });
                }
            }
            i = Math.max(peakAt + 1, i + 1);
        }
        return out;
    }

    /* ── everything ── */

    function analyse(env, opts = {}) {
        const durationMs = Math.round(env.rms.length * env.hopMs);
        const novelty = onsetNovelty(env);
        const onsets = pickOnsets(novelty, env.hopMs, opts.onsets);
        const tempo = estimateTempo(novelty, env.hopMs, opts.tempo);
        const beats = beatGrid(tempo, durationMs);
        const sections = findSections(env, opts.sections);
        // Sections work in 100 ms blocks; land each drop on the strongest
        // onset near it, which is where the hit actually is.
        for (const d of sections.drops) {
            let best = null;
            for (const o of onsets) {
                if (Math.abs(o.ms - d.ms) <= 400 && (!best || o.strength > best.strength)) best = o;
            }
            if (best) d.ms = best.ms;
        }
        // Loudness at each beat (slow), for keeping beat cues to loud parts.
        const blk = reblock(env, 100);
        const slow = movingAverage(blk.rms, Math.round(2000 / blk.blockMs));
        const loudAt = (ms) => toDb(slow[Math.min(slow.length - 1, Math.max(0, Math.round(ms / blk.blockMs)))] || 0);
        const med = median(Array.from(slow).map(toDb));
        // Downbeat guess: which beat of four lines up with the most onset energy.
        let downbeat = 0;
        if (beats.length >= 8) {
            const score = [0, 0, 0, 0];
            beats.forEach((ms, k) => { score[k % 4] += novelty[Math.min(novelty.length - 1, Math.round(ms / env.hopMs))] || 0; });
            downbeat = score.indexOf(Math.max(...score));
        }
        return {
            durationMs,
            hopMs: env.hopMs,
            fine: !!env.hp,
            tempo,
            beats: beats.map((ms, k) => ({ ms, index: k, loud: loudAt(ms) >= med, downbeat: (k - downbeat) % 4 === 0 })),
            onsets,
            ...sections,
        };
    }

    /* ── analysis + mapping → proposed cues ── */

    const SENSITIVITY = {
        low: { pct: 97, gapMs: 4000 },
        medium: { pct: 92, gapMs: 2000 },
        high: { pct: 85, gapMs: 1000 },
    };

    function defaultMapping() {
        return {
            drop: { type: 'scene', value: '', fade_ms: 0 },
            pullback: { type: 'scene', value: '', fade_ms: 2000 },
            build: { type: 'scene', value: '' },
            hit: { type: 'strobe', rate: 12, length_ms: 150, sensitivity: 'medium' },
            beat: { type: 'off', value: '', every: 4 },
        };
    }

    // One mapped moment → the cues it adds. `spanMs` is the build length.
    function cuesFor(map, atMs, spanMs) {
        const at = Math.max(0, Math.round(atMs));
        const fade = (base) => {
            const out = { ...base };
            const f = spanMs != null ? spanMs : map.fade_ms;
            if (f != null && f !== '' && +f > 0) out.fade_ms = Math.round(+f);
            return out;
        };
        switch (map.type) {
            case 'scene': return map.value ? [{ at_ms: at, action: 'activate_scene', parameters: fade({ scene: map.value }) }] : null;
            case 'palette': return map.value ? [{ at_ms: at, action: 'apply_palette', parameters: fade({ palette: map.value }) }] : null;
            case 'effect': return map.value ? [{ at_ms: at, action: 'start_effect', parameters: { effect: map.value } }] : null;
            case 'stop_effect': return [{ at_ms: at, action: 'stop_effect', parameters: map.value ? { effect: map.value } : {} }];
            case 'blackout': return [{ at_ms: at, action: 'blackout', parameters: {} }];
            case 'strobe': {
                const rate = Math.min(20, Math.max(1, +map.rate || 12));
                const len = spanMs != null ? spanMs : Math.max(50, +map.length_ms || 150);
                return [
                    { at_ms: at, action: 'strobe', parameters: { rate } },
                    { at_ms: at + Math.round(len), action: 'strobe', parameters: { rate: 'off' } },
                ];
            }
            default: return null;
        }
    }

    // Suggestions: [{ id, kind, at_ms, end_ms, cues, accepted }]. Kinds with
    // type 'off' (or no scene/palette/effect picked) add nothing; their
    // counts still come back in `counts` so the dialog can show them.
    function proposeCues(analysis, mapping, opts = {}) {
        const m = { ...defaultMapping(), ...(mapping || {}) };
        const maxCues = opts.maxSuggestions || 400;
        const taken = [];   // [ms, kind] already used, for de-duplication
        const near = (ms, win) => taken.some(t => Math.abs(t - ms) < win);
        const moments = { drop: [], pullback: [], build: [], hit: [], beat: [] };

        for (const d of analysis.drops || []) moments.drop.push({ at: d.ms, info: d });
        for (const p of analysis.pullbacks || []) moments.pullback.push({ at: p.ms, info: p });
        for (const b of analysis.builds || []) moments.build.push({ at: b.startMs, end: b.endMs, info: b });

        // Hits: the strongest onsets, spaced out, nudged onto the beat.
        const sens = SENSITIVITY[(m.hit && m.hit.sensitivity) || 'medium'] || SENSITIVITY.medium;
        const onsets = analysis.onsets || [];
        const cutoff = percentile(onsets.map(o => o.strength), sens.pct);
        const beatMs = (analysis.beats || []).map(b => b.ms);
        const snap = (ms) => {
            if (!beatMs.length || !(analysis.tempo && analysis.tempo.confidence >= 0.1)) return ms;
            let lo = 0, hi = beatMs.length - 1;
            while (lo < hi) { const mid = (lo + hi) >> 1; if (beatMs[mid] < ms) lo = mid + 1; else hi = mid; }
            let best = beatMs[lo];
            if (lo > 0 && Math.abs(beatMs[lo - 1] - ms) < Math.abs(best - ms)) best = beatMs[lo - 1];
            return Math.abs(best - ms) <= 70 ? best : ms;
        };
        const strong = onsets.filter(o => o.strength >= cutoff).sort((a, b) => b.strength - a.strength);
        const hitTimes = [];
        for (const o of strong) {
            const at = snap(o.ms);
            if (hitTimes.some(t => Math.abs(t - at) < sens.gapMs)) continue;
            hitTimes.push(at);
            moments.hit.push({ at, info: o });
        }
        moments.hit.sort((a, b) => a.at - b.at);

        const every = Math.max(1, Math.round(+(m.beat && m.beat.every) || 4));
        (analysis.beats || []).forEach((b) => {
            if (!b.loud) return;
            if (every === 4 ? !b.downbeat : b.index % every !== 0) return;
            moments.beat.push({ at: b.ms, info: b });
        });

        const counts = {};
        for (const k of KINDS) counts[k] = moments[k].length;

        const out = [];
        const dedupeMs = { drop: 0, pullback: 1000, build: 1000, hit: 500, beat: 150 };
        let n = 0;
        for (const kind of KINDS) {
            const map = m[kind] || { type: 'off' };
            for (const mo of moments[kind]) {
                if (out.length >= maxCues) break;
                if (dedupeMs[kind] && near(mo.at, dedupeMs[kind])) continue;
                const span = kind === 'build' ? mo.end - mo.at : null;
                const cues = cuesFor(map, mo.at, span);
                if (!cues) continue;
                taken.push(mo.at);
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
        SENSITIVITY,
        envelopeFromChannels,
        envelopeFromPeaks,
        onsetNovelty,
        pickOnsets,
        estimateTempo,
        beatGrid,
        findSections,
        analyse,
        defaultMapping,
        cuesFor,
        proposeCues,
        // exposed for tests
        _movingAverage: movingAverage,
        _percentile: percentile,
        _median: median,
    };
});
