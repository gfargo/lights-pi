/*
 * When the Check and Settings tabs fetch their data again.
 *
 * Switching to a tab used to refetch everything on it every time, even a
 * few seconds after the last visit: on Check, the pre-show check (an
 * integrity scan, a DMX read-back, a storage write test), the version (three
 * git commands on a workstation) and a request to GitHub's API, which allows
 * 60 an hour per address without a sign-in. Now a switch fetches a panel
 * again only when its last load is older than a limit; Refresh, Check and
 * Run buttons still fetch at once.
 *
 * Pure: no DOM, no network, no storage. templates/index.html keeps the
 * times and asks these.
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

    return { due, TAB_FRESH_MS };
});
