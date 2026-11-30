// SPDX-License-Identifier: Apache-2.0
// One-time move of browser settings saved under the project's earlier names
// ("omlx_*" and "nmlx_*" localStorage keys) to their "wardex_*" names. Load
// before other scripts.
(function () {
    try {
        var old = [];
        for (var i = 0; i < localStorage.length; i++) {
            var key = localStorage.key(i);
            if (key && (key.indexOf('omlx_') === 0 || key.indexOf('nmlx_') === 0)) old.push(key);
        }
        old.forEach(function (key) {
            var renamed = 'wardex_' + key.slice(5);
            if (localStorage.getItem(renamed) === null) {
                localStorage.setItem(renamed, localStorage.getItem(key));
            }
            localStorage.removeItem(key);
        });
    } catch (e) { /* storage unavailable: nothing to migrate */ }
})();
