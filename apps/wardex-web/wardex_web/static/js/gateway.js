/*
 * Claude Code and Codex routing, in Settings > Integrations. Talks to the
 * admin API in wardex/api/gateway_routes.py:
 *
 *   GET /admin/api/gateway         Claude status, plus `codex`
 *   PUT /admin/api/gateway         Claude settings, returns the same status
 *   PUT /admin/api/gateway/codex   Codex settings, returns the Codex status
 *
 * Every control saves on its own; the gateway reads the settings on each
 * request. The Anthropic API key is write-only: it is sent once and only its
 * last four characters ever come back.
 *
 * The helpers in WardexGateway are pure (no DOM, no fetch) so the tests run
 * them without a browser (tests/test_gateway_ui.py). `gatewaySettings()` is
 * the Alpine component behind templates/dashboard/_gateway.html.
 */
(function (global) {
    'use strict';

    var API = '/admin/api/gateway';
    var CLAUDE_ROUTES = ['local', 'claude', 'auto'];
    var CODEX_ROUTES = ['local', 'codex', 'auto'];
    // Share of a quota window at which Auto goes local; 100 = only when blocked.
    var THRESHOLDS = ['90', '95', '100'];
    var REFRESH_MS = 5000;
    // Windows shown before the first reading.
    var CLAUDE_WINDOWS = ['5h', '7d'];
    var COUNTERS = ['cloud', 'api_key', 'local', 'fallback', 'error'];

    function clone(value) {
        return value == null ? value : JSON.parse(JSON.stringify(value));
    }

    /* The segment for a threshold, or '' for a value set elsewhere (CLI,
       settings.json) that has no segment. */
    function thresholdKey(value) {
        var key = String(Math.round(Number(value) * 100));
        return THRESHOLDS.indexOf(key) >= 0 ? key : '';
    }

    /* "a, b" → ['a', 'b'], without blanks and repeats. */
    function parseChain(text) {
        return String(text == null ? '' : text).split(/[,\n]/)
            .map(function (part) { return part.trim(); })
            .filter(function (part, index, all) { return part && all.indexOf(part) === index; });
    }

    function formatChain(chain) {
        return (Array.isArray(chain) ? chain : []).join(', ');
    }

    /* Token cap typed by a person ("200,000", "200 000", "200.000"): its
       digits. Empty = 0 = no cap. Null when it holds anything else, so
       "1.5M" is refused instead of read as 15. */
    function parseCap(text) {
        var value = String(text == null ? '' : text).trim();
        if (!value) return 0;
        if (!/^\d+$/.test(value) && !/^\d{1,3}([,. \u00a0\u202f]\d{3})+$/.test(value)) return null;
        return Number(value.replace(/\D/g, ''));
    }

    function formatCap(cap) {
        return Number(cap) > 0 ? String(cap) : '';
    }

    /* Picker choices: none, the server's models, then the saved model when
       the server no longer lists it, so the picker still shows it. */
    function modelOptions(ids, saved) {
        var out = [{ value: '', missing: false }];
        var seen = { '': true };
        (ids || []).forEach(function (id) {
            if (!id || seen[id]) return;
            seen[id] = true;
            out.push({ value: id, missing: false });
        });
        if (saved && !seen[saved]) out.push({ value: saved, missing: true });
        return out;
    }

    /* {name, label, fraction, reset}; fraction is null before a reading. */
    function claudeWindows(quota) {
        var buckets = (quota && quota.buckets) || {};
        var extra = Object.keys(buckets).filter(function (key) {
            return CLAUDE_WINDOWS.indexOf(key) < 0 && buckets[key] && buckets[key].utilization != null;
        }).sort();
        return CLAUDE_WINDOWS.concat(extra).map(function (key) {
            var bucket = buckets[key] || {};
            return {
                name: key,
                label: key.replace(/_/g, ' '),
                fraction: bucket.utilization == null ? null : Number(bucket.utilization),
                reset: bucket.reset || null,
            };
        });
    }

    /* The windows of the limit family Codex is on. */
    function codexWindows(quota) {
        var limits = (quota && quota.limits) || {};
        var family = limits[quota && quota.active_limit] || limits.codex || limits[Object.keys(limits).sort()[0]];
        if (!family || !Object.keys(family).length) {
            return [
                { name: 'primary', label: '5h', fraction: null, reset: null },
                { name: 'secondary', label: 'weekly', fraction: null, reset: null },
            ];
        }
        return Object.keys(family).sort().map(function (name) {
            var used = family[name].used_percent;
            return {
                name: name,
                label: family[name].label || name,
                fraction: used == null ? null : Number(used) / 100,
                reset: family[name].reset || null,
            };
        });
    }

    function percent(fraction) {
        return fraction == null ? '–' : Math.round(fraction * 100) + '%';
    }

    function barWidth(fraction) {
        return Math.min(100, Math.max(0, Math.round((fraction || 0) * 100)));
    }

    function barTone(fraction) {
        if (fraction >= 0.95) return 'bg-red-500';
        return fraction >= 0.8 ? 'bg-amber-500' : 'bg-green-500';
    }

    /* "14:05" today, "Thu 14:05" on another day. */
    function clock(epoch, locale, now) {
        if (epoch == null) return '';
        var date = new Date(Number(epoch) * 1000);
        var today = new Date(now == null ? Date.now() : now);
        var options = { hour: '2-digit', minute: '2-digit', hour12: false };
        if (date.toDateString() !== today.toDateString()) options.weekday = 'short';
        try {
            return date.toLocaleString(locale || 'en', options);
        } catch (error) {
            return date.toISOString();
        }
    }

    function formatInt(value, locale) {
        var number = Math.round(Number(value) || 0);
        try { return number.toLocaleString(locale || 'en'); } catch (error) { return String(number); }
    }

    function fill(text, vars) {
        Object.keys(vars || {}).forEach(function (name) {
            text = String(text).split('{' + name + '}').join(String(vars[name]));
        });
        return text;
    }

    /* "Cloud 12 · Local 3", without zero counts. */
    function countsText(counters, t, locale) {
        return COUNTERS.filter(function (key) { return counters && counters[key] > 0; })
            .map(function (key) { return t('settings.gateway.count.' + key) + ' ' + formatInt(counters[key], locale); })
            .join(' · ');
    }

    function eventText(event) {
        if (!event) return '';
        return [event.model, event.detail].filter(Boolean).join(' · ');
    }

    /* Today's use of the API key; '' before the first billed request. */
    function usageText(usage, t, locale) {
        var today = usage && usage.today;
        if (!today || !(today.requests > 0)) return '';
        return fill(t('settings.gateway.claude.usage.today'), {
            requests: formatInt(today.requests, locale),
            input: formatInt((today.input_tokens || 0) + (today.cache_creation_input_tokens || 0), locale),
            output: formatInt(today.output_tokens, locale),
        });
    }

    function capText(usage, t, locale) {
        if (!usage || !usage.daily_token_limit) return '';
        return fill(t('settings.gateway.claude.usage.cap'), {
            used: formatInt(usage.capped_tokens_today, locale),
            limit: formatInt(usage.daily_token_limit, locale),
        });
    }

    var api = {
        API: API,
        CLAUDE_ROUTES: CLAUDE_ROUTES,
        CODEX_ROUTES: CODEX_ROUTES,
        THRESHOLDS: THRESHOLDS,
        thresholdKey: thresholdKey,
        parseChain: parseChain,
        formatChain: formatChain,
        parseCap: parseCap,
        formatCap: formatCap,
        modelOptions: modelOptions,
        claudeWindows: claudeWindows,
        codexWindows: codexWindows,
        percent: percent,
        barWidth: barWidth,
        barTone: barTone,
        clock: clock,
        countsText: countsText,
        eventText: eventText,
        usageText: usageText,
        capText: capText,
    };

    function tr(key, vars) {
        return fill(typeof global.t === 'function' ? global.t(key) : key, vars);
    }

    function uiLocale() {
        return (global.document && global.document.documentElement
            && global.document.documentElement.lang) || 'en';
    }

    /* Nested inside dashboard(): reads the parent's mainTab, activeTab,
       llmModels, stats and globalSettings. */
    function gatewaySettings() {
        return {
            G: api,
            claude: null,
            codex: null,
            // Text being typed. The key is dropped as soon as it is sent.
            chainText: '',
            capInput: '',
            keyInput: '',
            capInvalid: false,
            loading: false,
            savingRoute: false,
            checking: false,
            unavailable: false,
            errors: { claude: '', codex: '' },
            timer: null,
            _queue: Promise.resolve(),
            // Bumped by every save, so a refresh that started earlier is dropped.
            _revision: 0,

            init() {
                this.$watch('mainTab', () => { if (this.visible()) this.load(); });
                this.$watch('activeTab', () => { if (this.visible()) this.load(); });
                if (this.visible()) this.load();
                this.timer = setInterval(() => {
                    if (this.visible() && !document.hidden) this.load();
                }, REFRESH_MS);
            },

            destroy() { clearInterval(this.timer); },

            visible() { return this.mainTab === 'settings' && this.activeTab === 'integrations'; },

            async _request(method, path, body) {
                const options = { method, headers: {} };
                if (body !== undefined) {
                    options.headers['Content-Type'] = 'application/json';
                    options.body = JSON.stringify(body);
                }
                const response = await fetch(API + path, options);
                let data = null;
                try { data = await response.json(); } catch (error) { data = null; }
                if (!response.ok) {
                    const detail = data && typeof data.detail === 'string' && data.detail;
                    const err = new Error(detail || tr('settings.gateway.error'));
                    err.status = response.status;
                    throw err;
                }
                return data;
            },

            // -------------------------------------------------------- state

            _applyClaude(status) {
                // Text the user has not touched follows the server.
                const before = this.claude && this.claude.config;
                if (!before || this.chainText === formatChain(before.fallback_chain)) {
                    this.chainText = formatChain(status.config.fallback_chain);
                }
                if (!before || this.capInput === formatCap(before.api_key_daily_token_limit)) {
                    this.capInput = formatCap(status.config.api_key_daily_token_limit);
                }
                this.claude = status;
                // The dashboard posts its own copy of these with other
                // settings, so a stale one would undo the change made here.
                this.globalSettings.claude_code.mode = status.config.mode === 'local' ? 'local' : 'cloud';
            },

            _applyCodex(status) {
                this.codex = status;
                this.globalSettings.integrations.codex_model = status.config.local_model || null;
            },

            async load(refreshLogin) {
                const revision = this._revision;
                this.loading = true;
                try {
                    const status = await this._request('GET', refreshLogin ? '?refresh_login=true' : '');
                    if (revision !== this._revision) return;
                    this._applyClaude(status);
                    if (status.codex) this._applyCodex(status.codex);
                    this.unavailable = false;
                } catch (err) {
                    // A failed refresh keeps the last state on screen.
                    if (!this.claude) this.unavailable = true;
                } finally {
                    this.loading = false;
                }
            },

            async checkLogin() {
                this.checking = true;
                await this.load(true);
                this.checking = false;
            },

            /* Saves run one after another; `which` is 'claude' or 'codex'. */
            _save(which, patch) {
                this._revision += 1;
                this._queue = this._queue.then(async () => {
                    this.savingRoute = true;
                    try {
                        const status = await this._request('PUT', which === 'codex' ? '/codex' : '', patch);
                        if (which === 'codex') {
                            this._applyCodex(status);
                        } else {
                            this._applyClaude(status);
                            if (status.codex) this._applyCodex(status.codex);
                        }
                        this.errors[which] = '';
                    } catch (err) {
                        this.errors[which] = err.message;
                        // A new object redraws the controls with the saved values.
                        this[which] = clone(this[which]);
                    } finally {
                        this._revision += 1;
                        this.savingRoute = false;
                    }
                });
                return this._queue;
            },

            saveClaude(patch) { return this._save('claude', patch); },
            saveCodex(patch) { return this._save('codex', patch); },

            // ------------------------------------------------------- Claude

            claudeRoute() { return this.claude ? this.claude.config.mode : ''; },
            setClaudeRoute(route) {
                if (route !== this.claudeRoute()) this.saveClaude({ route_mode: route });
            },
            saveChain() {
                const chain = parseChain(this.chainText);
                const saved = this.claude.config.fallback_chain;
                this.chainText = formatChain(chain);
                if (this.chainText !== formatChain(saved)) this.saveClaude({ fallback_chain: chain });
            },
            async saveKey() {
                const key = this.keyInput.trim();
                this.keyInput = '';
                if (key) await this.saveClaude({ anthropic_api_key: key });
            },
            removeKey() { return this.saveClaude({ anthropic_api_key: '' }); },
            saveCap() {
                const cap = parseCap(this.capInput);
                this.capInvalid = cap === null;
                if (cap === null) return;
                this.capInput = formatCap(cap);
                if (cap !== (this.claude.config.api_key_daily_token_limit || 0)) {
                    this.saveClaude({ api_key_daily_token_limit: cap });
                }
            },
            apiKey() { return (this.claude && this.claude.config.api_key) || {}; },
            keyFromEnv() { return this.apiKey().source === 'env'; },
            showKeyRows() {
                return this.claudeRoute() === 'auto'
                    && (this.claude.config.api_key_fallback || !!this.apiKey().configured);
            },
            /* Claude tiers live in the general settings, like on the Status page. */
            async setTier(tier, model) {
                this.globalSettings.claude_code[tier + '_model'] = model || null;
                await this._queue;
                await this.saveClaudeCodeSettings();
                await this.load();
            },
            claudeLoginText() {
                const login = this.claude && this.claude.claude_login;
                if (!login) return '';
                if (!login.installed) return tr('settings.gateway.claude.login.missing');
                return login.logged_in
                    ? tr('settings.gateway.claude.login.on_hint')
                    : tr('settings.gateway.claude.login.off_hint');
            },
            claudeQuotaText() {
                const quota = this.claude && this.claude.quota;
                if (!quota) return '';
                if (quota.account_blocked_until) {
                    return tr('settings.gateway.blocked', {
                        reason: quota.account_block_reason || '', time: this.time(quota.account_blocked_until),
                    });
                }
                return quota.updated_at ? '' : tr('settings.gateway.claude.quota.unknown');
            },

            // -------------------------------------------------------- Codex

            codexRoute() { return this.codex ? this.codex.config.mode : ''; },
            setCodexRoute(route) {
                if (route !== this.codexRoute()) this.saveCodex({ route_mode: route });
            },
            codexLoginText() {
                const login = this.codex && this.codex.codex_login;
                if (!login) return '';
                if (!login.installed) return tr('settings.gateway.codex.login.missing');
                return login.logged_in
                    ? tr('settings.gateway.codex.login.on_hint')
                    : tr('settings.gateway.codex.login.off_hint');
            },
            codexQuotaText() {
                const quota = this.codex && this.codex.quota;
                if (!quota) return '';
                if (quota.blocked_until) {
                    return tr('settings.gateway.blocked', {
                        reason: quota.block_reason || '', time: this.time(quota.blocked_until),
                    });
                }
                if (!quota.updated_at) {
                    return tr(this.codexRoute() === 'auto'
                        ? 'settings.gateway.codex.quota.unknown' : 'settings.gateway.codex.quota.direct');
                }
                return quota.plan_type ? tr('settings.gateway.codex.quota.plan', { plan: quota.plan_type }) : '';
            },

            // ------------------------------------------------------- shared

            /* `wardex claude` / `wardex codex`, which follow the saved route. */
            command(tool) {
                const cli = (this.stats && this.stats.cli_prefix) || 'wardex';
                return (cli === 'wardex' ? cli : this.shellQuote(cli)) + ' ' + tool;
            },
            // Not `models`: that would hide the dashboard's own list from llmModels.
            modelChoices(saved) {
                return modelOptions((this.llmModels || []).map((model) => model.id), saved);
            },
            modelLabel(option) {
                if (!option.value) return tr('settings.gateway.no_model');
                return option.missing ? tr('settings.gateway.model_missing', { model: option.value }) : option.value;
            },
            time(epoch) { return clock(epoch, uiLocale()); },
            counts(status) { return countsText(status && status.counters, tr, uiLocale()); },
            usage() { return usageText(this.claude && this.claude.api_key_usage, tr, uiLocale()); },
            capUsage() { return capText(this.claude && this.claude.api_key_usage, tr, uiLocale()); },
            customThreshold(status) {
                const value = status && status.config.proactive_threshold;
                return value == null || thresholdKey(value) ? '' : tr('settings.gateway.threshold.custom', { percent: percent(value) });
            },
        };
    }

    global.WardexGateway = api;
    global.gatewaySettings = gatewaySettings;
    if (typeof module !== 'undefined' && module.exports) {
        module.exports = Object.assign({ gatewaySettings: gatewaySettings }, api);
    }
})(typeof window !== 'undefined' ? window : globalThis);
