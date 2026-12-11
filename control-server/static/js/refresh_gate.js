/*
 * When the Check and Settings tabs fetch their data again.
 *
 * Switching to a tab used to refetch everything on it every time, even a
 * few seconds after the last visit: on Check, the pre-show check (an
 * integrity scan, a DMX read-back, a storage write test), the version (three
 * git commands on a workstation) and a request to GitHub's API, which allows
 * 60 an hour per address without a sign-in. Now a switch fetches a panel
 * again only when its last load is older than a limit; Refresh, Check and
 * Run buttons still fetch at once. The latest release read from GitHub is
 * kept in sessionStorage for an hour.
 *
 * Pure: no DOM, no network, no storage. templates/index.html keeps the
 * times and the stored text and asks these.
 *
 * Loaded by templates/index.html as window.RefreshGate, and by
 * tests/js/refresh_gate.test.js under node (module.exports).
 */
(function (root, factory) {
    const api = factory();
    if (typeof module === 'object' && module.exports) module.exports = api;
    else root.RefreshGate = api;
})(typeof self !== 'undefined' ? self : this, function () {
    'use strict';

    const TAB_FRESH_MS = 60 * 1000;
    const RELEASE_FRESH_MS = 60 * 60 * 1000;

    /**
     * Is *key* due a load? *loadedAt* maps keys to the time of their last
     * load (any clock, the same as *nowMs*). Due when never loaded, when
     * older than *maxAgeMs*, or when its time is in the future (a clock
     * that went back).
     */
    function due(loadedAt, key, nowMs, maxAgeMs = TAB_FRESH_MS) {
        const at = loadedAt ? loadedAt[key] : undefined;
        if (typeof at !== 'number' || !Number.isFinite(at)) return true;
        const age = nowMs - at;
        return !(age >= 0 && age < maxAgeMs);
    }

    /** The text to keep for the latest release *tag* of *repo*, read at *nowMs* (Date.now()). */
    function packRelease(repo, tag, nowMs) {
        return JSON.stringify({ repo, tag, at: nowMs });
    }

    /**
     * The latest release kept in *raw* (packRelease's text, or null), as
     * {repo, tag}, when it is younger than *maxAgeMs*; else null. The caller
     * checks the repo: it may have been kept for another one.
     */
    function readRelease(raw, nowMs, maxAgeMs = RELEASE_FRESH_MS) {
        if (typeof raw !== 'string' || !raw) return null;
        let kept;
        try { kept = JSON.parse(raw); } catch { return null; }
        if (!kept || typeof kept !== 'object') return null;
        if (typeof kept.repo !== 'string' || !kept.repo || typeof kept.tag !== 'string' || !kept.tag) return null;
        if (due({ r: kept.at }, 'r', nowMs, maxAgeMs)) return null;
        return { repo: kept.repo, tag: kept.tag };
    }

    return { due, packRelease, readRelease, TAB_FRESH_MS, RELEASE_FRESH_MS };
});
