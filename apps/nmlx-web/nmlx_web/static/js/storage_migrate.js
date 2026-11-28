// SPDX-License-Identifier: Apache-2.0
// One-time move of browser settings saved before the oMLX -> nMLX rename
// ("omlx_*" localStorage keys) to their "nmlx_*" names. Load before other scripts.
(function () {
    try {
        var old = [];
        for (var i = 0; i < localStorage.length; i++) {
            var key = localStorage.key(i);
            if (key && key.indexOf('omlx_') === 0) old.push(key);
        }
        old.forEach(function (key) {
            var renamed = 'nmlx_' + key.slice(5);
            if (localStorage.getItem(renamed) === null) {
                localStorage.setItem(renamed, localStorage.getItem(key));
            }
            localStorage.removeItem(key);
        });
    } catch (e) { /* storage unavailable: nothing to migrate */ }
})();
