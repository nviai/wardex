/* SPDX-License-Identifier: Apache-2.0 */
/* Count formatting shared by dashboard tiles and usage history. */
(function () {
    const SCALE_STORAGE_KEY = 'wardex-number-scale';

    function countLocale() {
        return typeof document !== 'undefined' ? document.documentElement?.lang || 'en' : 'en';
    }

    function groupInteger(value, lang = countLocale()) {
        return Math.round(Number(value)).toLocaleString(lang);
    }

    // The exact grouped figure, with no compact unit.
    function exact(value, lang = countLocale()) {
        const number = Number(value);
        if (!Number.isFinite(number)) return '0';
        return groupInteger(number, lang);
    }

    function storedScale() {
        try {
            return typeof localStorage !== 'undefined'
                && localStorage.getItem(SCALE_STORAGE_KEY) === 'exact' ? 'exact' : 'compact';
        } catch (error) {
            return 'compact';
        }
    }

    let scale = storedScale();

    function getScale() {
        return scale;
    }

    function setScale(next) {
        scale = next === 'exact' ? 'exact' : 'compact';
        try {
            if (typeof localStorage !== 'undefined') {
                localStorage.setItem(SCALE_STORAGE_KEY, scale);
            }
        } catch (error) {
            // Storage can be unavailable in private or embedded contexts.
        }
    }

    window.wardexCount = { exact, scale: getScale, setScale };
})();
