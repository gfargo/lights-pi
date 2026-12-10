/*
 * "Get info" on a section of a song: tempo, beats, bars, loudness and key.
 *
 * Pure maths, no DOM and no network. The timeline editor decodes the
 * selected stretch of the song in this browser (Web Audio), hands the
 * samples here and shows the result beside the selection. Nothing runs on
 * the Pi: decoding and analysing a long section is CPU work that would
 * block its single worker, the show's status polls included.
 *
 * Tempo, beats and bars come from AudioCues (static/js/audio_cues.js):
 * onset flux → autocorrelation tempo with a half/double check → dynamic-
 * programming beat tracking → bar phase from the low band and colour
 * changes (4/4 assumed). On top of that this module adds:
 *   - the BPM from a straight-line fit through the tracked beats, which is
 *     finer than the autocorrelation lag;
 *   - loudness: average and peak level, dynamic range, a short energy curve,
 *     whether the section builds or falls away, and the bass/mid/treble mix;
 *   - the key, from a chroma profile matched against the Krumhansl–Kessler
 *     key profiles.
 *
 * Loaded by templates/index.html as window.SectionInfo (after audio_cues.js),
 * and by tests/js/section_info.test.js under node (module.exports).
 *
 *   analyseSection(channels, sampleRate, { offsetMs, fromMs, toMs })
 *       channels: Float32Arrays of the decoded audio from song time
 *       offsetMs. fromMs..toMs is the selection in song time (it may sit
 *       inside the window: a little audio either side steadies the beats at
 *       the edges). Every time in the result is song time.
 *   songLoudnessRank(peaks, resolutionMs, fromMs, toMs)
 *       how loud the selection is against the rest of the song, from the
 *       stored waveform alone.
 */
(function (root, factory) {
    const AC = (typeof module === 'object' && module.exports)
        ? require('./audio_cues.js')
        : root.AudioCues;
    const api = factory(AC);
    if (typeof module === 'object' && module.exports) module.exports = api;
    else root.SectionInfo = api;
})(typeof self !== 'undefined' ? self : this, function (AC) {
    'use strict';

    const HOP_MS = 10;
    const MIN_TEMPO_MS = 4000;     // AudioCues.estimateTempo needs this much
    const PITCHES = ['C', 'C♯', 'D', 'E♭', 'E', 'F', 'F♯', 'G', 'A♭', 'A', 'B♭', 'B'];
    // Krumhansl & Kessler (1982) probe-tone profiles, C major and C minor.
    const MAJOR = [6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88];
    const MINOR = [6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17];

    /* ── helpers ── */

    function toDb(x) { return 20 * Math.log10(Math.max(x, 1e-5)); }
    function round(x, d = 0) { const m = Math.pow(10, d); return Math.round(x * m) / m; }
    function mean(a) { let s = 0; for (const v of a) s += v; return a.length ? s / a.length : 0; }
    function percentile(values, p) {
        if (!values.length) return 0;
        const s = Array.from(values).sort((a, b) => a - b);
        return s[Math.min(s.length - 1, Math.max(0, Math.round((p / 100) * (s.length - 1))))];
    }
    function pearson(x, y) {
        const mx = mean(x), my = mean(y);
        let n = 0, dx = 0, dy = 0;
        for (let i = 0; i < x.length; i++) { const a = x[i] - mx, b = y[i] - my; n += a * b; dx += a * a; dy += b * b; }
        return dx > 0 && dy > 0 ? n / Math.sqrt(dx * dy) : 0;
    }

    // In-place radix-2 FFT (n a power of two), for the chroma frames.
    function fftPlan(n) {
        const rev = new Uint32Array(n);
        const bits = Math.round(Math.log2(n));
        for (let i = 0; i < n; i++) {
            let r = 0;
            for (let b = 0; b < bits; b++) r |= ((i >> b) & 1) << (bits - 1 - b);
            rev[i] = r;
        }
        const cos = new Float64Array(n / 2), sin = new Float64Array(n / 2);
        for (let i = 0; i < n / 2; i++) { cos[i] = Math.cos(2 * Math.PI * i / n); sin[i] = -Math.sin(2 * Math.PI * i / n); }
        const win = new Float64Array(n);
        for (let i = 0; i < n; i++) win[i] = 0.5 - 0.5 * Math.cos(2 * Math.PI * i / n);
        return { n, rev, cos, sin, win };
    }
    function fft(plan, re, im) {
        const { n, rev, cos, sin } = plan;
        for (let i = 0; i < n; i++) {
            const j = rev[i];
            if (j > i) { let t = re[i]; re[i] = re[j]; re[j] = t; t = im[i]; im[i] = im[j]; im[j] = t; }
        }
        for (let size = 2; size <= n; size <<= 1) {
            const half = size >> 1, step = n / size;
            for (let i = 0; i < n; i += size) {
                for (let k = 0; k < half; k++) {
                    const wr = cos[k * step], wi = sin[k * step];
                    const a = i + k, b = a + half;
                    const xr = re[b] * wr - im[b] * wi, xi = re[b] * wi + im[b] * wr;
                    re[b] = re[a] - xr; im[b] = im[a] - xi;
                    re[a] += xr; im[a] += xi;
                }
            }
        }
    }

    function mono(channels, from, to) {
        const nc = channels.length, out = new Float32Array(Math.max(0, to - from));
        for (let i = from; i < to; i++) {
            let s = 0;
            for (let c = 0; c < nc; c++) s += channels[c][i];
            out[i - from] = s / nc;
        }
        return out;
    }

    /* ── tempo ── */

    // Least-squares line through the beat times: the mean beat period over
    // the section, finer than the tracker's 10 ms frames.
    function fitPeriod(beats) {
        const n = beats.length;
        if (n < 4) return null;
        let sx = 0, sy = 0, sxx = 0, sxy = 0;
        for (let i = 0; i < n; i++) { sx += i; sy += beats[i]; sxx += i * i; sxy += i * beats[i]; }
        const d = n * sxx - sx * sx;
        return d > 0 ? (n * sxy - sx * sy) / d : null;
    }

    // How sure: 'steady' (a clear, regular beat), 'likely', 'unsure' or 'none'.
    // The tempo's confidence is the autocorrelation of the onset curve at the
    // beat; the beat timing's spread (jitter around the fitted line, as a
    // share of the period) can pull it down a level.
    function tempoLabel(confidence, jitter) {
        if (!(confidence > 0)) return 'none';
        let level = confidence >= 0.35 ? 2 : confidence >= 0.15 ? 1 : 0;
        if (jitter != null && jitter > 0.12) level = Math.max(0, level - 1);
        return ['unsure', 'likely', 'steady'][level];
    }

    /* ── loudness ── */

    // 100 ms blocks of the hop RMS (energy mean), from frame a to b.
    function blocks(rms, a, b, per) {
        const out = [];
        for (let i = a; i < b; i += per) {
            let s = 0, c = 0;
            for (let j = i; j < Math.min(b, i + per); j++) { s += rms[j] * rms[j]; c++; }
            out.push(Math.sqrt(s / Math.max(1, c)));
        }
        return out;
    }

    function loudness(env, a, b, x) {
        const per = Math.max(1, Math.round(100 / env.hopMs));
        const blk = blocks(env.rms, a, b, per);
        const db = blk.map(toDb);
        let peak = 0;
        for (let i = 0; i < x.length; i++) { const v = Math.abs(x[i]); if (v > peak) peak = v; }
        let e = 0;
        for (let i = a; i < b; i++) e += env.rms[i] * env.rms[i];
        const avgDb = toDb(Math.sqrt(e / Math.max(1, b - a)));
        // Ignore the near-silent blocks for the range, as loudness meters do.
        const audible = db.filter(v => v > avgDb - 30);
        const rangeDb = audible.length ? percentile(audible, 95) - percentile(audible, 10) : 0;
        // The shape over the section: first third against last third, and
        // whether the middle rises above both (a swell) or sinks (a break).
        const third = Math.max(1, Math.floor(db.length / 3));
        const lvl = (arr) => toDb(Math.sqrt(mean(arr.map(v => Math.pow(10, v / 10)))));
        const first = lvl(db.slice(0, third)), last = lvl(db.slice(-third)), middle = lvl(db.slice(third, db.length - third));
        const change = last - first;
        let trend = 'steady';
        if (db.length >= 6) {
            if (change >= 3) trend = 'builds';
            else if (change <= -3) trend = 'falls away';
            else if (middle - Math.max(first, last) >= 3) trend = 'swells in the middle';
            else if (Math.min(first, last) - middle >= 3) trend = 'dips in the middle';
        }
        // A short curve for a sparkline: up to 48 points, 0–1 over the top 30 dB.
        const nPts = Math.min(48, db.length);
        const pts = [];
        for (let k = 0; k < nPts; k++) {
            const i0 = Math.floor(k * db.length / nPts), i1 = Math.max(i0 + 1, Math.floor((k + 1) * db.length / nPts));
            pts.push(lvl(db.slice(i0, i1)));
        }
        const top = pts.length ? Math.max(...pts) : 0;
        const curve = pts.map(v => round(Math.min(1, Math.max(0, (v - (top - 30)) / 30)), 3));
        // Bass / mids / treble: each band's share of the energy.
        let bands = null;
        if (env.bands) {
            const sum = { low: 0, mid: 0, high: 0 };
            for (const k of Object.keys(sum)) for (let i = a; i < b; i++) sum[k] += env.bands[k][i] * env.bands[k][i];
            const tot = sum.low + sum.mid + sum.high;
            if (tot > 0) bands = { low: round(sum.low / tot, 2), mid: round(sum.mid / tot, 2), high: round(sum.high / tot, 2) };
        }
        let brightnessHz = null;
        if (env.centroid) {
            let s = 0, w = 0;
            for (let i = a; i < b; i++) { s += env.centroid[i] * env.rms[i]; w += env.rms[i]; }
            if (w > 0) brightnessHz = Math.round(s / w);
        }
        return {
            averageDb: round(avgDb, 1),
            peakDb: round(toDb(peak), 1),
            rangeDb: round(rangeDb, 1),
            trend, changeDb: round(change, 1),
            curve, bands, brightnessHz,
        };
    }

    /* ── key ── */

    // Chroma: the energy in each pitch class over the section, from 8192-point
    // frames (~2.7 Hz bins at 22 kHz) between 55 Hz and 2 kHz, log-compressed
    // so one loud note doesn't decide it.
    function chroma(x, sampleRate) {
        const dec = Math.max(1, Math.floor(sampleRate / 22050));
        const sr = sampleRate / dec;
        const N = 8192, hop = 4096;
        const m = Math.floor(x.length / dec);
        if (m < N) return null;
        const plan = fftPlan(N);
        const binHz = sr / N;
        const kLo = Math.ceil(55 / binHz), kHi = Math.min(N / 2, Math.floor(2000 / binHz));
        const pc = new Int8Array(N / 2 + 1).fill(-1);
        for (let k = kLo; k <= kHi; k++) {
            const midi = 69 + 12 * Math.log2((k * binHz) / 440);
            pc[k] = ((Math.round(midi) % 12) + 12) % 12;
        }
        const out = new Float64Array(12);
        const re = new Float64Array(N), im = new Float64Array(N);
        let frames = 0;
        for (let s = 0; s + N <= m; s += hop) {
            for (let i = 0; i < N; i++) {
                let v = 0;
                for (let d = 0; d < dec; d++) v += x[(s + i) * dec + d];
                re[i] = (v / dec) * plan.win[i];
                im[i] = 0;
            }
            fft(plan, re, im);
            const frame = new Float64Array(12);
            let tot = 0;
            for (let k = kLo; k <= kHi; k++) {
                const p = re[k] * re[k] + im[k] * im[k];
                frame[pc[k]] += p; tot += p;
            }
            if (tot <= 1e-9) continue;
            let mx = 0;
            for (let c = 0; c < 12; c++) mx = Math.max(mx, frame[c]);
            for (let c = 0; c < 12; c++) out[c] += Math.log1p(100 * frame[c] / mx);
            frames++;
        }
        if (!frames) return null;
        return Array.from(out, v => v / frames);
    }

    // The key whose profile best matches the chroma. Confidence: the
    // correlation, and how far it stands above the next key that isn't its
    // relative major/minor (those share the notes and are often a toss-up).
    function keyFromChroma(ch) {
        if (!ch || Math.max(...ch) - Math.min(...ch) < 1e-6) return null;
        const scores = [];
        for (let t = 0; t < 12; t++) {
            for (const [mode, prof] of [['major', MAJOR], ['minor', MINOR]]) {
                const rot = ch.map((_, i) => ch[(i + t) % 12]);
                scores.push({ tonic: t, mode, r: pearson(rot, prof) });
            }
        }
        scores.sort((a, b) => b.r - a.r);
        const best = scores[0];
        const relTonic = best.mode === 'major' ? (best.tonic + 9) % 12 : (best.tonic + 3) % 12;
        const relMode = best.mode === 'major' ? 'minor' : 'major';
        const relative = scores.find(s => s.tonic === relTonic && s.mode === relMode);
        const rival = scores.find(s => s !== best && s !== relative);
        const margin = best.r - rival.r;
        const label = best.r >= 0.6 && margin >= 0.08 ? 'likely' : 'unsure';
        return {
            name: `${PITCHES[best.tonic]} ${best.mode}`,
            tonic: PITCHES[best.tonic], mode: best.mode,
            confidence: round(best.r, 2), margin: round(margin, 2), label,
            relative: relative ? `${PITCHES[relative.tonic]} ${relative.mode}` : null,
        };
    }

    /* ── the section ── */

    function analyseSection(channels, sampleRate, opts = {}) {
        if (!AC) throw new Error('AudioCues is not loaded');
        const offsetMs = opts.offsetMs || 0;
        const len = channels && channels.length ? channels[0].length : 0;
        const windowEnd = offsetMs + (len / sampleRate) * 1000;
        const fromMs = Math.max(offsetMs, opts.fromMs != null ? opts.fromMs : offsetMs);
        const toMs = Math.min(windowEnd, opts.toMs != null ? opts.toMs : windowEnd);
        const durationMs = Math.max(0, toMs - fromMs);
        const out = { fromMs: Math.round(fromMs), toMs: Math.round(toMs), durationMs: Math.round(durationMs) };
        if (!len || !(sampleRate > 0) || durationMs < 500) return { ...out, empty: true };

        const env = AC.envelopeFromChannels(channels, sampleRate, HOP_MS);
        const hop = env.hopMs;
        const a = Math.max(0, Math.round((fromMs - offsetMs) / hop));
        const b = Math.min(env.rms.length, Math.round((toMs - offsetMs) / hop));
        const s0 = Math.round(((fromMs - offsetMs) / 1000) * sampleRate);
        const s1 = Math.round(((toMs - offsetMs) / 1000) * sampleRate);
        const x = mono(channels, Math.max(0, s0), Math.min(len, s1));

        out.loudness = loudness(env, a, b, x);
        out.silent = out.loudness.averageDb < -60;

        const novelty = AC.onsetNovelty(env);
        const sel = novelty.subarray(a, b);

        // Tempo from the selection alone (the margin may be another section).
        out.tempo = { bpm: null, confidence: 0, label: 'none', alternatives: [] };
        out.beats = []; out.downbeats = [];
        if (durationMs >= MIN_TEMPO_MS && !out.silent) {
            const st = AC.sectionTempo(sel, hop);
            if (st.bpm) {
                // Beats over the whole window, so the edges sit on onsets too,
                // then only those inside the selection.
                const all = AC.trackBeats(novelty, hop, st.periodMs);
                const inSel = all.filter(ms => ms + offsetMs >= fromMs - 1 && ms + offsetMs <= toMs + 1);
                const period = fitPeriod(inSel) || st.periodMs;
                let jitter = null;
                if (inSel.length >= 4) {
                    const t0 = mean(inSel) - period * (inSel.length - 1) / 2;
                    jitter = Math.sqrt(mean(inSel.map((ms, i) => Math.pow(ms - (t0 + i * period), 2)))) / period;
                }
                // The fit only refines: a fit far from the tracker's period
                // means the beats skipped, so keep the tracker's.
                const usePeriod = Math.abs(period - st.periodMs) / st.periodMs <= 0.04 ? period : st.periodMs;
                const bpm = round(60000 / usePeriod, 1);
                out.tempo = {
                    bpm,
                    periodMs: round(usePeriod, 1),
                    barMs: round(usePeriod * 4),
                    confidence: st.confidence,
                    jitter: jitter == null ? null : round(jitter, 3),
                    label: tempoLabel(st.confidence, jitter),
                    // Half and double time, and whether the beat grid backs them.
                    alternatives: (st.alternatives || []).map(x => ({ bpm: x.bpm, likely: !!x.likely })),
                    octaveUnsure: !!st.octaveUnsure,
                };
                // Bars (4/4 assumed): AudioCues' bar phase over the window's beats.
                const beats = all.map(ms => ({ ms, section: 0 }));
                AC.barsAndPhrases(beats, env, [{ periodMs: usePeriod }]);
                const acc = AC.beatAccents(beats, env);
                const ph = beats.length >= 8 ? AC.barPhase(acc, 0, beats.length) : null;
                const keep = (ms) => ms + offsetMs >= fromMs - 1 && ms + offsetMs <= toMs + 1;
                out.beats = beats.filter(x => keep(x.ms)).map(x => Math.round(x.ms + offsetMs));
                out.downbeats = beats.filter(x => x.downbeat && keep(x.ms)).map(x => Math.round(x.ms + offsetMs));
                out.bars = { count: out.downbeats.length, strength: ph ? ph.strength : 0, label: ph && ph.strength >= 0.5 ? 'clear' : 'a guess' };
            }
        }

        // Key: needs a few seconds of pitched sound.
        out.key = durationMs >= 3000 && !out.silent ? keyFromChroma(chroma(x, sampleRate)) : null;
        return out;
    }

    // Where the selection's loudness sits in the whole song, from the stored
    // waveform ([{peak, rms}] or [[peak, rms]] every resolutionMs, song time):
    // the share of the song (0–1) that is quieter than the selection's mean.
    function songLoudnessRank(peaks, resolutionMs, fromMs, toMs) {
        if (!peaks || !peaks.length || !(resolutionMs > 0)) return null;
        const rmsOf = (p) => (Array.isArray(p) ? (p[1] || 0) : ((p && p.rms) || 0));
        const all = peaks.map(rmsOf);
        const i0 = Math.max(0, Math.floor(fromMs / resolutionMs)), i1 = Math.min(all.length, Math.ceil(toMs / resolutionMs));
        if (i1 <= i0) return null;
        let e = 0;
        for (let i = i0; i < i1; i++) e += all[i] * all[i];
        const level = Math.sqrt(e / (i1 - i0));
        let below = 0;
        for (const v of all) if (v < level * (1 - 1e-9)) below++;
        return round(below / all.length, 2);
    }

    // Beat times to drop cues on: every `every` beats, counted so that they
    // land on the downbeats (every 1, 2, 4, 8, 16: beat, 1 and 3, bar, …).
    function cueTimes(info, every) {
        if (!info || !info.beats || !info.beats.length) return [];
        const n = Math.max(1, Math.round(every) || 1);
        const first = info.downbeats && info.downbeats.length ? Math.max(0, info.beats.indexOf(info.downbeats[0])) : 0;
        const out = [];
        for (let i = first % n; i < info.beats.length; i += n) out.push(info.beats[i]);
        return out;
    }

    return {
        analyseSection,
        songLoudnessRank,
        cueTimes,
        tempoLabel,
        keyFromChroma,
        chroma,
        fitPeriod,
        PITCHES,
    };
});
