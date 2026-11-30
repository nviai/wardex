/*
 * Agent Hooks tab: the browser counterpart of the macOS app's Agent Hooks
 * screen (apps/wardex-mac/.../AgentHooksScreen.swift). Talks to the admin API
 * under /admin/api/agent-hooks (wardex/api/hooks_routes.py):
 *
 *   GET  /admin/api/agent-hooks              settings snapshot
 *   PUT  /admin/api/agent-hooks              save settings, returns a snapshot
 *   GET  /admin/api/agent-hooks/stats        effect per feature + benefit
 *   GET  /admin/api/agent-hooks/samples      redacted samples (store_samples)
 *   POST /admin/api/agent-hooks/flag         wrong_block / wrong_allow / helpful
 *   POST /admin/api/agent-hooks/install/{claude|codex}
 *   POST /admin/api/agent-hooks/uninstall/{claude|codex}
 *
 * Switches and modes save at once (the server applies them on the next tool
 * call); numeric knobs collect in the draft and save with Apply.
 *
 * The helpers in WardexAgentHooks are pure (no DOM, no fetch) so the tests run
 * them under node (tests/test_agent_hooks_ui.py). `agentHooks()` is the
 * Alpine component behind templates/dashboard/_agent_hooks.html.
 */
(function (global) {
    'use strict';

    var API = '/admin/api/agent-hooks';
    var MODES = ['off', 'shadow', 'on'];
    var GROUPS = ['tokens', 'cache', 'safety', 'llm'];
    var RANGES = [1, 7, 30];
    var FLAG_KINDS = ['wrong_block', 'wrong_allow', 'helpful'];
    // settings.agents keys, the install endpoint's agent and the display name.
    var AGENTS = [
        { key: 'claude_code', install: 'claude', name: 'Claude Code' },
        { key: 'codex', install: 'codex', name: 'Codex' },
    ];
    // Stats refresh while the tab is visible, like the app's 5 s loop.
    var REFRESH_MS = 5000;
    var SAMPLE_LIMIT = 50;

    // Proposal §4 order. `unit` says what "saved" means in the Effect table.
    var FEATURES = [
        { id: 'cmd_rewrite', code: 'T1', group: 'tokens', unit: 'tokens', event: 'PreToolUse · Bash' },
        { id: 'output_compress', code: 'T2', group: 'tokens', unit: 'tokens', event: 'PostToolUse · Bash' },
        { id: 'test_summary', code: 'T3', group: 'tokens', unit: 'tokens', event: 'PostToolUse · Bash' },
        { id: 'read_guard', code: 'T4', group: 'tokens', unit: 'tokens', event: 'PreToolUse · Read' },
        { id: 'mcp_trim', code: 'T5', group: 'tokens', unit: 'tokens', event: 'PostToolUse · MCP' },
        { id: 'model_switch_guard', code: 'C1', group: 'cache', unit: 'warnings', event: 'PreModelSwitch' },
        { id: 'resume_cache_notice', code: 'C2', group: 'cache', unit: 'warnings', event: 'SessionStart' },
        { id: 'bash_risk', code: 'S1', group: 'safety', unit: 'actions', event: 'PreToolUse · Bash' },
        { id: 'secret_scan', code: 'S2', group: 'safety', unit: 'actions', event: 'PreToolUse · Write/Edit' },
        { id: 'generated_guard', code: 'S4', group: 'safety', unit: 'actions', event: 'PreToolUse · Write/Edit' },
        { id: 'auto_dry_run', code: 'S5', group: 'safety', unit: 'actions', event: 'PreToolUse · Bash' },
        { id: 'rule_check', code: 'S3', group: 'llm', unit: 'actions', event: 'PreToolUse · Write/Edit' },
        { id: 'diff_review', code: 'Q1', group: 'llm', unit: 'actions', event: 'PostToolUse · Write/Edit' },
    ];

    // Numeric knobs (Tuning). Each row is shown only when the server reports
    // the feature; `actions` rows pick FEATURE_ACTIONS values and save at once.
    var TUNING = [
        { id: 'compress_threshold', feature: 'output_compress', fields: [{ key: 'threshold_tokens', unit: 'tokens' }] },
        { id: 'keep_lines', feature: 'output_compress', fields: [{ key: 'keep_head_lines' }, { key: 'keep_tail_lines', unit: 'lines' }] },
        { id: 'path_min', feature: 'read_guard', fields: [{ key: 'path_rule_min_tokens', unit: 'tokens' }] },
        { id: 'large_read', feature: 'read_guard', fields: [{ key: 'max_read_tokens', unit: 'tokens' }], action: true },
        { id: 'switch_min', feature: 'model_switch_guard', fields: [{ key: 'min_context_tokens', unit: 'tokens' }], action: true },
        { id: 'resume_min', feature: 'resume_cache_notice', fields: [{ key: 'min_usd', unit: 'USD', step: 0.05 }] },
        { id: 'test_threshold', feature: 'test_summary', fields: [{ key: 'threshold_tokens', unit: 'tokens' }] },
        { id: 'mcp_threshold', feature: 'mcp_trim', fields: [{ key: 'threshold_tokens', unit: 'tokens' }] },
        { id: 'generated_action', feature: 'generated_guard', fields: [], action: true },
        { id: 'rule_timeout', feature: 'rule_check', fields: [{ key: 'timeout_ms', unit: 'ms' }], llm: true },
        { id: 'review_limits', feature: 'diff_review', fields: [{ key: 'min_changed_lines', unit: 'lines' }, { key: 'timeout_ms', unit: 'ms' }], llm: true },
    ];

    // Labels of FEATURE_ACTIONS values (i18n keys).
    var ACTION_LABELS = {
        deny: 'agent_hooks.tune.deny',
        add_limit: 'agent_hooks.tune.add_limit',
        confirm: 'agent_hooks.tune.confirm',
        ask: 'agent_hooks.tune.confirm',
        warn: 'agent_hooks.tune.warn',
    };

    // §6.3 benefit assumptions with the server's limits (hooks_routes._stats).
    var ASSUMPTIONS = {
        turns_remaining: { value: 20, min: 0, max: 10000, integer: true },
        cache_write_usd_per_mtok: { value: 5.0, min: 0, max: 1000 },
        cache_read_usd_per_mtok: { value: 0.2, min: 0, max: 1000 },
        prefill_tok_per_s: { value: 3000, min: 1, max: 1e7 },
    };

    // Decisions that say nothing about what a safety/LLM feature did.
    var QUIET_DECISIONS = ['noop', 'allow', 'override', 'skip', 'error', 'timeout'];

    function defaultAssumptions() {
        var out = {};
        Object.keys(ASSUMPTIONS).forEach(function (key) { out[key] = ASSUMPTIONS[key].value; });
        return out;
    }

    function clone(value) {
        return value == null ? value : JSON.parse(JSON.stringify(value));
    }

    /* JSON with sorted keys, so two settings objects compare by content. */
    function stableStringify(value) {
        if (Array.isArray(value)) return '[' + value.map(stableStringify).join(',') + ']';
        if (value && typeof value === 'object') {
            return '{' + Object.keys(value).sort().map(function (key) {
                return JSON.stringify(key) + ':' + stableStringify(value[key]);
            }).join(',') + '}';
        }
        return JSON.stringify(value === undefined ? null : value);
    }

    function sameSettings(a, b) {
        return stableStringify(a) === stableStringify(b);
    }

    function featureInfo(id) {
        for (var i = 0; i < FEATURES.length; i++) if (FEATURES[i].id === id) return FEATURES[i];
        return null;
    }

    /* Features the server knows. An older server reports fewer; those rows
       are hidden rather than shown as Off. */
    function knownFeatures(settings, group) {
        var features = settings && settings.features;
        var hasList = features && Object.keys(features).length > 0;
        return FEATURES.filter(function (info) {
            return (!group || info.group === group) && (!hasList || features[info.id] !== undefined);
        });
    }

    function modeOf(settings, feature) {
        var config = settings && settings.features && settings.features[feature];
        return config && config.mode ? config.mode : 'off';
    }

    /* Each change below edits `settings` in place, so the component can apply
       the same change to the saved copy and to the draft. */
    function setMode(settings, feature, mode) {
        if (MODES.indexOf(mode) < 0) return settings;
        settings.features = settings.features || {};
        settings.features[feature] = Object.assign({}, settings.features[feature], { mode: mode });
        return settings;
    }

    /* Every known feature, leaving the local-model ones alone while that tier is off. */
    function setAllModes(settings, mode) {
        var llm = !!(settings.llm && settings.llm.enabled);
        knownFeatures(settings).forEach(function (info) {
            if (info.group === 'llm' && !llm) return;
            setMode(settings, info.id, mode);
        });
        return settings;
    }

    function normalizePath(path) {
        var text = String(path == null ? '' : path).trim();
        while (text.length > 1 && text.endsWith('/')) text = text.slice(0, -1);
        return text;
    }

    function addProject(settings, path) {
        var clean = normalizePath(path);
        settings.projects = settings.projects || [];
        if (!clean || settings.projects.some(function (p) { return p.path === clean; })) return settings;
        settings.projects.push({ path: clean, features: {} });
        return settings;
    }

    function removeProject(settings, path) {
        settings.projects = (settings.projects || []).filter(function (p) { return p.path !== path; });
        return settings;
    }

    function projectMode(settings, path, feature) {
        var projects = (settings && settings.projects) || [];
        for (var i = 0; i < projects.length; i++) {
            if (projects[i].path !== path) continue;
            var config = (projects[i].features || {})[feature];
            return config && config.mode ? config.mode : 'inherit';
        }
        return 'inherit';
    }

    /* "inherit" drops the override; otherwise the project's mode for that feature. */
    function setProjectMode(settings, path, feature, mode) {
        (settings.projects || []).forEach(function (project) {
            if (project.path !== path) return;
            var features = Object.assign({}, project.features || {});
            if (mode === 'inherit') delete features[feature];
            else if (MODES.indexOf(mode) >= 0) features[feature] = { mode: mode };
            project.features = features;
        });
        return settings;
    }

    /* Clamp numeric knobs to >= 0 like the server does (_merge_feature). */
    function clampKnob(value) {
        var number = Number(value);
        return Number.isFinite(number) ? Math.max(0, number) : 0;
    }

    function clampAssumption(key, value) {
        var spec = ASSUMPTIONS[key];
        var number = Number(value);
        if (!spec) return number;
        if (!Number.isFinite(number)) return spec.value;
        number = Math.min(spec.max, Math.max(spec.min, number));
        return spec.integer ? Math.round(number) : number;
    }

    function statsQuery(days, assumptions) {
        var params = new URLSearchParams({ days: String(RANGES.indexOf(days) >= 0 ? days : 7) });
        Object.keys(ASSUMPTIONS).forEach(function (key) {
            var value = assumptions && assumptions[key] !== undefined ? assumptions[key] : ASSUMPTIONS[key].value;
            params.set(key, String(clampAssumption(key, value)));
        });
        return params.toString();
    }

    function sameAssumptions(assumptions) {
        return Object.keys(ASSUMPTIONS).every(function (key) {
            return Number(assumptions[key]) === ASSUMPTIONS[key].value;
        });
    }

    // ----------------------------------------------------------- formatting

    function translate(t, key, vars) {
        var text = typeof t === 'function' ? t(key) : key;
        Object.keys(vars || {}).forEach(function (name) {
            text = String(text).split('{' + name + '}').join(String(vars[name]));
        });
        return text;
    }

    function formatInt(value, locale) {
        var number = Math.round(Number(value) || 0);
        try { return number.toLocaleString(locale || 'en'); } catch (error) { return String(number); }
    }

    function formatPercent(ratio) {
        return Math.round(Number(ratio) * 100) + '%';
    }

    function formatUsd(value) {
        return value == null ? '–' : '$' + Number(value).toFixed(2);
    }

    function formatDuration(seconds) {
        if (seconds == null) return '–';
        var s = Number(seconds);
        if (s < 60) return s.toFixed(1) + ' s';
        if (s < 3600) return (s / 60).toFixed(1) + ' min';
        return (s / 3600).toFixed(1) + ' h';
    }

    function formatMs(value) {
        return value == null ? '–' : Number(value).toFixed(1) + ' ms';
    }

    /* The Saved column: tokens (with ratio), warnings shown, or nothing. */
    function savedText(info, s, t, locale) {
        if (!s) return '–';
        var d = s.decisions || {};
        if (info.unit === 'warnings') {
            var shown = (d.ask || 0) + (d.warn || 0) + (d.notice || 0);
            return shown ? translate(t, 'agent_hooks.effect.warnings', { count: formatInt(shown, locale) }) : '–';
        }
        if (info.unit === 'tokens') {
            if (!(s.tokens_saved > 0)) {
                // T1 shortens commands before they run: its savings show up in the bench.
                return s.applied > 0 && info.id === 'cmd_rewrite' ? t('agent_hooks.effect.see_bench') : '–';
            }
            var ratio = s.saved_ratio != null ? ' (' + formatPercent(s.saved_ratio) + ')' : '';
            return formatInt(s.tokens_saved, locale) + ratio;
        }
        return '–';
    }

    /* The Guard column: the metric that says a feature goes too far. */
    function guardText(info, s, t, locale) {
        if (!s) return '';
        var d = s.decisions || {};
        if (info.id === 'output_compress') {
            var opens = s.raw_open != null ? s.raw_open : (d.raw_open || 0);
            return translate(t, 'agent_hooks.guard.raw_open', { count: formatInt(opens, locale) });
        }
        if (info.id === 'cmd_rewrite') {
            var skipped = s.skip_auto != null ? s.skip_auto : (d.skip_auto || 0);
            return skipped > 0 ? translate(t, 'agent_hooks.guard.skip_auto', { count: formatInt(skipped, locale) }) : '';
        }
        if (info.id === 'read_guard') {
            return translate(t, 'agent_hooks.guard.denied', { count: formatInt(d.deny || 0, locale) });
        }
        if (info.unit !== 'actions') return '';
        // Safety and LLM features: the two most frequent meaningful decisions.
        return Object.keys(d)
            .filter(function (key) { return QUIET_DECISIONS.indexOf(key) < 0 && key.indexOf('flag_') !== 0 && d[key] > 0; })
            .sort(function (a, b) { return d[b] - d[a] || (a < b ? -1 : 1); })
            .slice(0, 2)
            .map(function (key) { return key + ' ' + formatInt(d[key], locale); })
            .join(' · ');
    }

    /* Share of asks let through anyway, plus decisions flagged wrong. */
    function overridesText(s, t, locale) {
        if (!s) return '–';
        var parts = [];
        if (s.override_rate != null) parts.push(formatPercent(s.override_rate));
        else if (s.overrides > 0) parts.push(formatInt(s.overrides, locale));
        var flags = s.flags || {};
        var flagged = Object.keys(flags).reduce(function (sum, key) { return sum + (flags[key] || 0); }, 0);
        if (flagged > 0) parts.push(translate(t, 'agent_hooks.effect.flags', { count: formatInt(flagged, locale) }));
        return parts.length ? parts.join(' · ') : '–';
    }

    /* "On 120 tok vs holdout 0 tok per call", or null without a holdout arm. */
    function holdoutText(holdout, t) {
        if (!holdout || !holdout.on || !holdout.holdout) return null;
        function per(arm) {
            if (arm.tokens_saved_per_event > 0) return Math.round(arm.tokens_saved_per_event) + ' tok';
            if (arm.applied_per_event != null) return translate(t, 'agent_hooks.effect.acted_share', { percent: formatPercent(arm.applied_per_event) });
            return '–';
        }
        return translate(t, 'agent_hooks.effect.holdout', { on: per(holdout.on), holdout: per(holdout.holdout) });
    }

    var ELIGIBILITY_TONES = {
        eligible: 'bg-green-50 text-green-700 border-green-200',
        tune: 'bg-amber-50 text-amber-700 border-amber-200',
        active: 'bg-sky-50 text-sky-700 border-sky-200',
        needs_data: 'bg-neutral-50 text-neutral-700 border-neutral-200',
    };

    function eligibilityTone(status) {
        return ELIGIBILITY_TONES[status] || ELIGIBILITY_TONES.needs_data;
    }

    function eligibilityLabel(status, t) {
        return ELIGIBILITY_TONES[status] ? t('agent_hooks.eligibility.' + status) : String(status || '');
    }

    var FILE_TONES = {
        trusted: 'bg-green-50 text-green-700 border-green-200',
        modified: 'bg-amber-50 text-amber-700 border-amber-200',
        missing: 'bg-red-50 text-red-700 border-red-200',
    };

    function totals(stats) {
        var features = (stats && stats.features) || {};
        return Object.keys(features).reduce(function (sum, key) {
            var f = features[key] || {};
            sum.calls += f.events || 0;
            if (TOKEN_IDS.indexOf(key) >= 0) sum.saved += Math.max(0, f.tokens_saved || 0);
            return sum;
        }, { calls: 0, saved: 0 });
    }
    var TOKEN_IDS = FEATURES.filter(function (f) { return f.unit === 'tokens'; }).map(function (f) { return f.id; });

    function describeValue(value) {
        if (value === null || value === undefined) return 'null';
        if (Array.isArray(value)) return '[' + value.map(describeValue).join(', ') + ']';
        if (typeof value === 'object') return '{…}';
        return String(value);
    }

    /* One line per sample: size change, then its redacted fields by name. */
    function sampleSummary(sample, locale) {
        var parts = [];
        var fields = Object.assign({}, (sample && sample.sample) || {});
        var before = sample && sample.tokens_before != null ? sample.tokens_before : fields.tokens_before;
        var after = sample && sample.tokens_after != null ? sample.tokens_after : fields.tokens_after;
        if (before > 0 && after != null) {
            parts.push(formatInt(before, locale) + ' → ' + formatInt(after, locale) + ' tok');
            delete fields.tokens_before;
            delete fields.tokens_after;
        }
        Object.keys(fields).sort().forEach(function (key) {
            parts.push(key + '=' + describeValue(fields[key]));
        });
        return parts.join('  ');
    }

    function sampleTime(ts, locale, now) {
        if (ts == null) return '';
        var date = new Date(Number(ts) * 1000);
        var today = new Date(now == null ? Date.now() : now);
        try {
            return date.toDateString() === today.toDateString()
                ? date.toLocaleTimeString(locale || 'en', { hour: '2-digit', minute: '2-digit' })
                : date.toLocaleDateString(locale || 'en', { month: 'short', day: 'numeric' });
        } catch (error) {
            return date.toISOString();
        }
    }

    function errorDetail(data, fallback) {
        if (data && typeof data.detail === 'string' && data.detail) return data.detail;
        return fallback;
    }

    var api = {
        API: API,
        MODES: MODES,
        GROUPS: GROUPS,
        RANGES: RANGES,
        FLAG_KINDS: FLAG_KINDS,
        AGENTS: AGENTS,
        FEATURES: FEATURES,
        TUNING: TUNING,
        ACTION_LABELS: ACTION_LABELS,
        ASSUMPTIONS: ASSUMPTIONS,
        FILE_TONES: FILE_TONES,
        defaultAssumptions: defaultAssumptions,
        clone: clone,
        stableStringify: stableStringify,
        sameSettings: sameSettings,
        featureInfo: featureInfo,
        knownFeatures: knownFeatures,
        modeOf: modeOf,
        setMode: setMode,
        setAllModes: setAllModes,
        normalizePath: normalizePath,
        addProject: addProject,
        removeProject: removeProject,
        projectMode: projectMode,
        setProjectMode: setProjectMode,
        clampKnob: clampKnob,
        clampAssumption: clampAssumption,
        statsQuery: statsQuery,
        sameAssumptions: sameAssumptions,
        translate: translate,
        formatInt: formatInt,
        formatUsd: formatUsd,
        formatDuration: formatDuration,
        formatMs: formatMs,
        savedText: savedText,
        guardText: guardText,
        overridesText: overridesText,
        holdoutText: holdoutText,
        eligibilityTone: eligibilityTone,
        eligibilityLabel: eligibilityLabel,
        totals: totals,
        sampleSummary: sampleSummary,
        sampleTime: sampleTime,
        errorDetail: errorDetail,
    };

    function uiLocale() {
        try {
            var lang = global.document && global.document.documentElement.lang;
            return lang && Intl.NumberFormat.supportedLocalesOf(lang).length ? lang : 'en';
        } catch (error) {
            return 'en';
        }
    }

    function tr(key) {
        return typeof global.t === 'function' ? global.t(key) : key;
    }

    /* Alpine component for the tab. Nested inside dashboard(), so it reads
       the parent's `mainTab`. */
    function agentHooks() {
        return {
            H: api,
            loaded: null,
            draft: null,
            agents: {},
            projectFiles: null,
            settingsPath: '',
            featureActions: {},
            stats: null,
            statsDays: 7,
            assumptions: defaultAssumptions(),
            samples: [],
            samplesFeature: '',
            loading: false,
            saving: false,
            busyAgent: null,
            error: '',
            notice: '',
            unavailable: false,
            newProjectPath: '',
            timer: null,
            _queue: Promise.resolve(),
            _statsRequest: null,

            init() {
                this.$watch('mainTab', (tab) => {
                    if (tab === 'hooks') this.load();
                });
                if (this.mainTab === 'hooks') this.load();
                this.timer = setInterval(() => {
                    if (this.mainTab === 'hooks' && this.loaded && !document.hidden) this.refreshStats();
                }, REFRESH_MS);
            },

            destroy() {
                clearInterval(this.timer);
                if (this._statsRequest) this._statsRequest.abort();
            },

            locale() { return uiLocale(); },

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
                    const err = new Error(errorDetail(data, tr('agent_hooks.error.request')));
                    err.status = response.status;
                    throw err;
                }
                return data;
            },

            _apply(snapshot) {
                this.loaded = clone(snapshot.settings);
                this.draft = clone(snapshot.settings);
                this._applyMeta(snapshot);
            },

            _applyMeta(snapshot) {
                this.agents = snapshot.agents || {};
                this.projectFiles = Array.isArray(snapshot.project_files) ? snapshot.project_files : null;
                this.settingsPath = snapshot.settings_path || '';
                this.featureActions = snapshot.actions || {};
            },

            async load() {
                // Keep unsaved knob edits when the tab is shown again.
                if (this.loaded && this.hasPendingChanges()) {
                    await this.refreshStats();
                    return;
                }
                this.loading = true;
                try {
                    this._apply(await this._request('GET', ''));
                    this.unavailable = false;
                    this.error = '';
                } catch (err) {
                    this.unavailable = err.status === 503;
                    this.error = err.message;
                } finally {
                    this.loading = false;
                }
                if (this.loaded) await this.refreshStats();
            },

            async refreshStats() {
                if (this._statsRequest) this._statsRequest.abort();
                const request = new AbortController();
                this._statsRequest = request;
                try {
                    const response = await fetch(API + '/stats?' + statsQuery(this.statsDays, this.assumptions),
                        { signal: request.signal });
                    if (response.ok && !request.signal.aborted) this.stats = await response.json();
                } catch (error) {
                    // Stats are secondary: keep the last ones and stay quiet.
                }
                if (this.storeSamples()) await this.refreshSamples();
                else this.samples = [];
            },

            async refreshSamples() {
                try {
                    const params = new URLSearchParams({ limit: String(SAMPLE_LIMIT) });
                    if (this.samplesFeature) params.set('feature', this.samplesFeature);
                    const data = await this._request('GET', '/samples?' + params);
                    this.samples = (data && data.samples) || [];
                } catch (error) {
                    this.samples = [];
                }
            },

            setStatsDays(days) {
                if (RANGES.indexOf(days) < 0 || days === this.statsDays) return;
                this.statsDays = days;
                this.refreshStats();
            },

            setAssumption(key, value) {
                const next = clampAssumption(key, value);
                if (this.assumptions[key] === next) return;
                this.assumptions = Object.assign({}, this.assumptions, { [key]: next });
                this.refreshStats();
            },

            resetAssumptions() {
                this.assumptions = defaultAssumptions();
                this.refreshStats();
            },

            assumptionsChanged() { return !sameAssumptions(this.assumptions); },

            hasPendingChanges() {
                return !!(this.draft && this.loaded) && !sameSettings(this.draft, this.loaded);
            },

            /* Apply one change and save it right away (switches and modes).
               The saved copy goes out, so unsaved knob edits stay in the
               draft; saves run one after another. */
            update(change) {
                if (!this.loaded) return Promise.resolve();
                if (this.draft) change(this.draft);
                this._queue = this._queue.then(async () => {
                    const settings = clone(this.loaded);
                    change(settings);
                    this.saving = true;
                    try {
                        const snapshot = await this._request('PUT', '', settings);
                        // Knob edits typed meanwhile stay; the change is
                        // already in the draft.
                        const edited = this.draft && !sameSettings(this.draft, settings);
                        this.loaded = clone(snapshot.settings);
                        this._applyMeta(snapshot);
                        if (!edited) this.draft = clone(snapshot.settings);
                        this.error = '';
                    } catch (err) {
                        this.error = err.message;
                        this.draft = clone(this.loaded);
                    } finally {
                        this.saving = false;
                    }
                });
                return this._queue;
            },

            async save() {
                await this._queue;
                if (!this.hasPendingChanges()) return;
                const settings = clone(this.draft);
                this.saving = true;
                try {
                    this._apply(await this._request('PUT', '', settings));
                    this.error = '';
                    this.notice = tr('agent_hooks.notice.saved');
                } catch (err) {
                    this.error = err.message;
                } finally {
                    this.saving = false;
                }
            },

            revert() {
                this.draft = clone(this.loaded);
            },

            // ------------------------------------------------ settings views

            enabled() { return !!(this.draft && this.draft.enabled); },
            storeSamples() { return !!(this.draft && this.draft.store_samples); },
            llmEnabled() { return !!(this.draft && this.draft.llm && this.draft.llm.enabled); },
            supportsLLM() { return !!(this.loaded && this.loaded.llm); },
            agentEnabled(key) {
                const agents = (this.draft && this.draft.agents) || {};
                return agents[key] !== false;
            },
            mode(feature) { return modeOf(this.draft, feature); },
            features(group) { return knownFeatures(this.loaded, group); },
            title(info) { return tr('agent_hooks.feature.' + info.id + '.title'); },
            detail(info) { return tr('agent_hooks.feature.' + info.id + '.detail'); },
            featureLabel(info) { return info.code + ' ' + this.title(info); },
            hasFeature(feature) { return !!(this.draft && this.draft.features && this.draft.features[feature]); },
            tuningRows() {
                return TUNING.filter((row) => this.hasFeature(row.feature));
            },
            actions(feature) {
                return (this.featureActions && this.featureActions[feature]) || [];
            },
            actionOf(feature) {
                const config = this.draft && this.draft.features && this.draft.features[feature];
                return config ? config.action : '';
            },
            knob(feature, key) {
                const config = this.draft && this.draft.features && this.draft.features[feature];
                return config && config[key] !== undefined ? config[key] : 0;
            },

            // ------------------------------------------------------ changes

            setEnabled(value) { return this.update((s) => { s.enabled = !!value; }); },
            setFailPolicy(value) {
                if (value !== 'open' && value !== 'closed') return Promise.resolve();
                return this.update((s) => { s.fail_policy = value; });
            },
            setMetrics(value) { return this.update((s) => { s.metrics_enabled = !!value; }); },
            setStoreSamples(value) { return this.update((s) => { s.store_samples = !!value; }); },
            setHoldout(value) {
                const percent = Math.min(50, Math.max(0, Math.round(Number(value) || 0)));
                return this.update((s) => { s.holdout_percent = percent; });
            },
            setLLM(value) {
                return this.update((s) => { s.llm = Object.assign({}, s.llm, { enabled: !!value }); });
            },
            setLLMModel(value) {
                if (!this.draft) return;
                this.draft.llm = Object.assign({}, this.draft.llm, { model: String(value || '').trim() });
            },
            setLLMMaxTokens(value) {
                if (!this.draft) return;
                const tokens = Math.min(4096, Math.max(16, Math.round(Number(value) || 0)));
                this.draft.llm = Object.assign({}, this.draft.llm, { max_tokens: tokens });
            },
            setAgentEnabled(key, value) {
                return this.update((s) => { s.agents = Object.assign({}, s.agents, { [key]: !!value }); });
            },
            setFeatureMode(feature, value) { return this.update((s) => setMode(s, feature, value)); },
            setAll(value) {
                if (MODES.indexOf(value) < 0) return Promise.resolve();
                return this.update((s) => setAllModes(s, value));
            },
            setAction(feature, value) {
                return this.update((s) => {
                    if (s.features && s.features[feature]) s.features[feature] = Object.assign({}, s.features[feature], { action: value });
                });
            },
            setKnob(feature, key, value) {
                if (!this.hasFeature(feature)) return;
                this.draft.features[feature] = Object.assign({}, this.draft.features[feature], { [key]: clampKnob(value) });
            },

            // ------------------------------------------------------- agents

            installStatus(agent) { return this.agents[agent.install] || null; },
            installed(agent) {
                const status = this.installStatus(agent);
                return !!(status && status.installed);
            },
            agentSublabel(agent) {
                const status = this.installStatus(agent);
                if (!status) return '';
                if (status.installed && status.complete === false) {
                    return status.path + ' · ' + tr('agent_hooks.agent.partial');
                }
                return status.path || '';
            },
            async toggleInstall(agent) {
                const install = !this.installed(agent);
                this.busyAgent = agent.install;
                try {
                    const snapshot = await this._request('POST', (install ? '/install/' : '/uninstall/') + agent.install);
                    this._applyMeta(snapshot);
                    this.notice = !install ? ''
                        : tr(agent.install === 'codex' ? 'agent_hooks.notice.codex_trust' : 'agent_hooks.notice.claude_restart');
                    this.error = '';
                } catch (err) {
                    this.error = err.message;
                } finally {
                    this.busyAgent = null;
                }
            },

            // ------------------------------------------------------- effect

            featureStats(feature) { return (this.stats && this.stats.features && this.stats.features[feature]) || null; },
            calls(feature) {
                const s = this.featureStats(feature);
                return s ? formatInt(s.events, this.locale()) : '–';
            },
            acted(feature) {
                const s = this.featureStats(feature);
                return s ? formatInt(s.applied, this.locale()) : '–';
            },
            saved(info) { return savedText(info, this.featureStats(info.id), tr, this.locale()); },
            guard(info) { return guardText(info, this.featureStats(info.id), tr, this.locale()); },
            p95(feature) {
                const s = this.featureStats(feature);
                return formatMs(s ? s.latency_ms_p95 : null);
            },
            overrides(feature) { return overridesText(this.featureStats(feature), tr, this.locale()); },
            holdout(feature) {
                const s = this.featureStats(feature);
                return holdoutText(s && s.holdout, tr);
            },
            eligibility(feature) {
                const s = this.featureStats(feature);
                return (s && s.eligibility) || null;
            },
            eligibilityTone(status) { return eligibilityTone(status); },
            eligibilityLabel(status) { return eligibilityLabel(status, tr); },
            totalLine() {
                const sum = totals(this.stats);
                if (!sum.calls) return tr('agent_hooks.effect.empty');
                return translate(tr, 'agent_hooks.effect.total', {
                    calls: formatInt(sum.calls, this.locale()),
                    tokens: formatInt(sum.saved, this.locale()),
                });
            },
            benefit() { return (this.stats && this.stats.benefit) || null; },
            benefitTiles() {
                const b = this.benefit();
                if (!b) return [];
                const p = b.potential || {};
                const tokens = (v) => (v == null ? '–' : formatInt(v, this.locale()) + ' tok');
                return [
                    { id: 'usd', value: formatUsd(b.usd_saved), potential: p.usd_saved > 0 ? formatUsd(p.usd_saved) : null },
                    { id: 'context', value: tokens(b.context_tokens_saved), potential: p.context_tokens_saved > 0 ? tokens(p.context_tokens_saved) : null },
                    { id: 'resent', value: tokens(b.resent_tokens_avoided), potential: p.resent_tokens_avoided > 0 ? tokens(p.resent_tokens_avoided) : null },
                    { id: 'prefill', value: formatDuration(b.prefill_seconds_saved), potential: p.prefill_seconds_saved > 0 ? formatDuration(p.prefill_seconds_saved) : null },
                ];
            },
            potentialLine(value) { return translate(tr, 'agent_hooks.benefit.potential', { value }); },

            // -------------------------------------------------------- flags

            async flag(feature, kind, agent, sampleId) {
                if (!feature || FLAG_KINDS.indexOf(kind) < 0) return;
                const body = { feature, kind };
                if (agent) body.agent = agent;
                if (sampleId != null) body.sample_id = sampleId;
                try {
                    await this._request('POST', '/flag', body);
                    this.notice = tr('agent_hooks.notice.flagged');
                    this.error = '';
                    await this.refreshStats();
                } catch (err) {
                    this.error = err.message;
                }
            },

            /* <select> flag menu: "agent:kind" or "kind", reset after use. */
            onFlagSelect(event, feature, agent, sampleId) {
                const value = event.target.value;
                event.target.value = '';
                if (!value) return;
                const parts = value.split(':');
                const kind = parts.pop();
                this.flag(feature, kind, parts[0] || agent || null, sampleId);
            },

            flagLabel(kind) { return tr('agent_hooks.flag.' + kind); },

            // ------------------------------------------------------ samples

            setSamplesFeature(value) {
                this.samplesFeature = value || '';
                this.refreshSamples();
            },
            sampleCode(sample) {
                const info = featureInfo(sample && sample.feature);
                return info ? info.code : (sample && sample.feature) || '–';
            },
            sampleTime(sample) { return sampleTime(sample && sample.ts, this.locale()); },
            sampleSummary(sample) { return sampleSummary(sample, this.locale()); },
            sampleDecision(sample) {
                return [sample.decision, sample.mode].filter(Boolean).join(' · ');
            },

            // ----------------------------------------------------- projects

            projects() { return (this.draft && this.draft.projects) || []; },
            addProjectPath() {
                const path = normalizePath(this.newProjectPath);
                if (!path) return;
                if (path[0] !== '/' && path[0] !== '~') {
                    this.error = tr('agent_hooks.projects.absolute');
                    return;
                }
                this.newProjectPath = '';
                this.update((s) => addProject(s, path));
            },
            removeProjectPath(path) { return this.update((s) => removeProject(s, path)); },
            projectMode(path, feature) { return projectMode(this.draft, path, feature); },
            setProjectMode(path, feature, value) {
                return this.update((s) => setProjectMode(s, path, feature, value));
            },
            fileTone(state) { return FILE_TONES[state] || 'bg-neutral-50 text-neutral-700 border-neutral-200'; },
            fileLabel(state) {
                return FILE_TONES[state] ? tr('agent_hooks.project_files.' + state) : String(state || '');
            },

            footer() {
                if (this.notice) return this.notice;
                if (!this.settingsPath) return '';
                return translate(tr, 'agent_hooks.footer.path', { path: this.settingsPath });
            },
        };
    }

    api.agentHooks = agentHooks;
    global.WardexAgentHooks = api;
    global.agentHooks = agentHooks;
    if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof window !== 'undefined' ? window : globalThis);
