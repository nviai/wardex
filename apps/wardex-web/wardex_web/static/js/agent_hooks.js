/*
 * Agent Hooks tab. Talks to the admin API under /admin/api/agent-hooks
 * (wardex/api/hooks_routes.py):
 *
 *   GET  /admin/api/agent-hooks              settings snapshot
 *   PUT  /admin/api/agent-hooks              save settings, returns a snapshot
 *   GET  /admin/api/agent-hooks/stats        effect per feature
 *   GET  /admin/api/agent-hooks/samples      redacted samples (store_samples)
 *   POST /admin/api/agent-hooks/flag         wrong_block / wrong_allow / helpful
 *   POST /admin/api/agent-hooks/install/{claude|codex}
 *   POST /admin/api/agent-hooks/uninstall/{claude|codex}
 *   POST /admin/api/agent-hooks/pause        {paused} sets the kill switch
 *   POST /admin/api/agent-hooks/reset-modes  every mode back to recommended
 *
 * Three sub-tabs, as in the app: Setup (a three-step checklist and one
 * switch per protection), Activity (effect and samples) and Advanced
 * (Off / Shadow / On modes, behaviour, tuning, projects).
 *
 * Switches, modes and the model picker save at once (the server applies them
 * on the next tool call); numeric knobs and text fields collect in the draft
 * and save with Apply.
 *
 * The helpers in WardexAgentHooks are pure (no DOM, no fetch) so the tests run
 * them under node (tests/test_agent_hooks_ui.py). `agentHooks()` is the
 * Alpine component behind templates/dashboard/_agent_hooks.html.
 */
(function (global) {
    'use strict';

    var API = '/admin/api/agent-hooks';
    var MODES = ['off', 'shadow', 'on'];
    var GROUPS = ['safety', 'llm'];
    // Sub-tabs, like the app's AgentHooksTab.
    var TABS = [
        { id: 'setup', icon: 'list-checks' },
        { id: 'activity', icon: 'chart-column' },
        { id: 'advanced', icon: 'sliders-horizontal' },
    ];
    // Setup's checklist. `model` is left out on a server without the
    // local-model tier.
    var STEPS = ['enable', 'install', 'model'];
    var TAB_STORAGE_KEY = 'wardex_agent_hooks_tab';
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

    // Display order. `llm` features need the local-model tier; S6 and S7 work
    // on pattern rules alone and use the local model too when it is on.
    var FEATURES = [
        { id: 'bash_risk', code: 'S1', group: 'safety', event: 'PreToolUse · Bash' },
        { id: 'secret_scan', code: 'S2', group: 'safety', event: 'PreToolUse · Write/Edit' },
        { id: 'injection_check', code: 'S6', group: 'safety', event: 'PostToolUse · Web/MCP' },
        { id: 'pii_mask', code: 'S7', group: 'safety', event: 'PostToolUse · Bash/Read/Web/MCP · gateway' },
        { id: 'generated_guard', code: 'S4', group: 'safety', event: 'PreToolUse · Write/Edit' },
        { id: 'auto_dry_run', code: 'S5', group: 'safety', event: 'PreToolUse · Bash' },
        { id: 'rule_check', code: 'S3', group: 'llm', event: 'PreToolUse · Write/Edit' },
        { id: 'diff_review', code: 'Q1', group: 'llm', event: 'PostToolUse · Write/Edit' },
    ];

    // Knobs (Tuning). Each row is shown only when the server reports the
    // feature; `action` rows pick FEATURE_ACTIONS values and save at once;
    // `llm` rows only matter while Local model checks is on.
    var TUNING = [
        { id: 'generated_action', feature: 'generated_guard', fields: [], action: true },
        { id: 'injection_timeout', feature: 'injection_check', fields: [{ key: 'timeout_ms', unit: 'ms' }], llm: true },
        { id: 'pii_timeout', feature: 'pii_mask', fields: [{ key: 'timeout_ms', unit: 'ms' }], llm: true },
        { id: 'rule_timeout', feature: 'rule_check', fields: [{ key: 'timeout_ms', unit: 'ms' }], llm: true },
        { id: 'review_limits', feature: 'diff_review', fields: [{ key: 'min_changed_lines', unit: 'lines' }, { key: 'timeout_ms', unit: 'ms' }], llm: true },
    ];

    // Labels of FEATURE_ACTIONS values (i18n keys).
    var ACTION_LABELS = {
        deny: 'agent_hooks.tune.deny',
        ask: 'agent_hooks.tune.confirm',
    };

    // Decisions that say nothing about what a feature did. S7's `pass` and
    // `llm_clear` (nothing found) stay quiet; its mask / restore /
    // gateway_* decisions show.
    var QUIET_DECISIONS = ['noop', 'allow', 'pass', 'llm_clear', 'override', 'skip', 'error', 'timeout'];

    // S7: what it can hide, in wardex/agent_hooks/pii.py ALL_KINDS order.
    // `llm` kinds need Local model checks.
    var PII_FEATURE = 'pii_mask';
    var PII_KINDS = [
        { id: 'email', llm: false },
        { id: 'phone', llm: false },
        { id: 'card', llm: false },
        { id: 'national_id', llm: false },
        { id: 'name', llm: true },
        { id: 'age', llm: true },
        { id: 'address', llm: true },
    ];
    // The server cuts the custom prompt here.
    var PII_PROMPT_MAX = 600;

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

    /* Three-way merge of settings objects: what `mine` changed from `base`
       wins, everything else comes from `server`, so saving here never
       reverts a change made elsewhere (CLI, the app) after this page loaded. */
    function mergeSettings(server, base, mine) {
        const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
        const isObj = (v) => v !== null && typeof v === 'object' && !Array.isArray(v);
        if (!isObj(server) || !isObj(mine)) return same(mine, base) ? clone(server) : clone(mine);
        const b = isObj(base) ? base : {};
        const out = clone(server);
        for (const key of Object.keys(mine)) {
            if (key in server) out[key] = mergeSettings(server[key], b[key], mine[key]);
            else if (!same(mine[key], b[key])) out[key] = clone(mine[key]);
        }
        for (const key of Object.keys(b)) {
            if (!(key in mine)) delete out[key];
        }
        return out;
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

    function tabInfo(id) {
        for (var i = 0; i < TABS.length; i++) if (TABS[i].id === id) return TABS[i];
        return null;
    }

    /* The sub-tab for a stored or linked id. Ids of older layouts
       (general, guard, tokens) open Setup. */
    function tabOrSetup(id) {
        return tabInfo(id) ? id : 'setup';
    }

    // ------------------------------------------------------------- Setup

    function llmOn(settings) {
        return !!(settings && settings.llm && settings.llm.enabled);
    }

    /* S3 and Q1 only work through the local model. S6 and S7 do not need
       it: they fall back to pattern rules. */
    function needsLLM(info) {
        return !!info && info.group === 'llm';
    }

    function protectionBlocked(settings, info) {
        return needsLLM(info) && !llmOn(settings);
    }

    /* What a protection's switch shows for a mode. Shadow reads as off,
       with a "Measuring" note. */
    function protectionToggle(mode) {
        return { on: mode === 'on', measuring: mode === 'shadow' };
    }

    /* The mode a protection's switch writes: On or Off, never Shadow. */
    function protectionMode(on) {
        return on ? 'on' : 'off';
    }

    /* The model the checks use now, or null. `models` is the server's
       loaded chat models (smallest first), or not an array when the server
       does not report them. An empty saved model means Automatic: the
       first loaded one. */
    function activeLLMModel(models, saved) {
        if (!Array.isArray(models)) return null;
        var ids = models.map(function (model) { return model && model.id; })
            .filter(function (id) { return typeof id === 'string' && id; });
        var current = String(saved == null ? '' : saved).trim();
        if (!current) return ids.length ? ids[0] : null;
        return ids.indexOf(current) >= 0 ? current : null;
    }

    /* A server that does not report loaded models counts as having one. */
    function llmModelAvailable(models, saved) {
        return !Array.isArray(models) || activeLLMModel(models, saved) !== null;
    }

    /* The line under the model picker: {key, model}. */
    function llmModelStatus(models, saved) {
        if (!Array.isArray(models)) return { key: 'unknown', model: '' };
        var active = activeLLMModel(models, saved);
        if (active) return { key: 'using', model: active };
        var current = String(saved == null ? '' : saved).trim();
        return current ? { key: 'saved_not_loaded', model: current } : { key: 'none', model: '' };
    }

    /* 'installed', 'reinstall' (installed, but some hooks are missing or
       out of date) or 'not_installed'. */
    function installState(status) {
        if (!status || !status.installed) return 'not_installed';
        return status.complete === false ? 'reinstall' : 'installed';
    }

    function setupSteps(settings) {
        return settings && settings.llm ? STEPS.slice() : STEPS.slice(0, 2);
    }

    /* 'done', 'todo' or 'attention' for one step. `context` is
       {settings, paused, agents, llmModels}. */
    function stepState(step, context) {
        var c = context || {};
        var settings = c.settings || {};
        if (step === 'enable') {
            if (!settings.enabled) return 'todo';
            return c.paused ? 'attention' : 'done';
        }
        if (step === 'install') {
            var states = Object.keys(c.agents || {}).map(function (key) { return installState(c.agents[key]); });
            if (states.indexOf('reinstall') >= 0) return 'attention';
            return states.indexOf('installed') >= 0 ? 'done' : 'todo';
        }
        if (step === 'model') {
            if (!llmOn(settings)) return 'todo';
            return llmModelAvailable(c.llmModels, settings.llm.model) ? 'done' : 'attention';
        }
        return 'todo';
    }

    /* Every known feature (or only those in `ids`), leaving the local-model
       ones alone while that tier is off. */
    function setAllModes(settings, mode, ids) {
        var llm = !!(settings.llm && settings.llm.enabled);
        knownFeatures(settings).forEach(function (info) {
            if (ids && ids.indexOf(info.id) < 0) return;
            if (info.group === 'llm' && !llm) return;
            setMode(settings, info.id, mode);
        });
        return settings;
    }

    /* Features among `infos` whose saved mode differs from the recommended one. */
    function offRecommended(settings, recommended, infos) {
        if (!recommended || !settings || !settings.features) return [];
        return (infos || []).filter(function (info) {
            var config = settings.features[info.id];
            return !!(recommended[info.id] && config && config.mode && config.mode !== recommended[info.id]);
        });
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

    // ------------------------------------------------- local model, S7

    /* "4.3 GB" (GiB, one decimal), or '' when the size is unknown. */
    function formatGigabytes(bytes) {
        var number = Number(bytes);
        return number > 0 ? (number / Math.pow(1024, 3)).toFixed(1) + ' GB' : '';
    }

    /* Model picker choices: Automatic (''), the loaded models in the
       server's order (smallest first), then the saved model when it is not
       loaded, so the picker still shows it. */
    function llmModelOptions(models, saved) {
        var out = [{ value: '', kind: 'automatic', size: null }];
        var seen = { '': true };
        (Array.isArray(models) ? models : []).forEach(function (model) {
            var id = model && typeof model.id === 'string' ? model.id : '';
            if (!id || seen[id]) return;
            seen[id] = true;
            out.push({ value: id, kind: 'loaded', size: model.size || null });
        });
        var current = String(saved == null ? '' : saved).trim();
        if (!seen[current]) out.push({ value: current, kind: 'not_loaded', size: null });
        return out;
    }

    function llmModelLabel(option, t) {
        if (!option) return '';
        if (option.kind === 'automatic') return translate(t, 'agent_hooks.llm_model.automatic');
        if (option.kind === 'not_loaded') return translate(t, 'agent_hooks.llm_model.not_loaded', { model: option.value });
        var size = formatGigabytes(option.size);
        return size ? option.value + ' · ' + size : option.value;
    }

    /* S7 kinds on; a missing list means every kind (the server default). */
    function piiKinds(settings) {
        var config = settings && settings.features && settings.features[PII_FEATURE];
        if (!config) return [];
        return Array.isArray(config.kinds) ? config.kinds : PII_KINDS.map(function (k) { return k.id; });
    }

    /* Turn one kind on or off, keeping the canonical order. The last kind
       stays on: the server reads an empty list as "every kind". */
    function setPIIKind(settings, kind, on) {
        var config = settings && settings.features && settings.features[PII_FEATURE];
        if (!config) return settings;
        var current = piiKinds(settings);
        var next = current.filter(function (k) { return k !== kind; });
        if (on) next.push(kind);
        if (!next.length) return settings;
        var known = PII_KINDS.map(function (k) { return k.id; });
        var ordered = known.filter(function (k) { return next.indexOf(k) >= 0; })
            .concat(next.filter(function (k) { return known.indexOf(k) < 0; }).sort());
        settings.features[PII_FEATURE] = Object.assign({}, config, { kinds: ordered });
        return settings;
    }

    /* Never-hide values: one per line when the text has line breaks (so a
       value may hold a comma), else comma-separated. Trimmed, blanks and
       repeats dropped. */
    function parseAllowList(text) {
        var value = String(text == null ? '' : text);
        var parts = /[\r\n]/.test(value) ? value.split(/\r?\n|\r/) : value.split(',');
        var seen = {};
        return parts.map(function (part) { return part.trim(); }).filter(function (part) {
            if (!part || seen[part]) return false;
            seen[part] = true;
            return true;
        });
    }

    /* The list back as text that parses to the same list. */
    function formatAllowList(values) {
        var list = Array.isArray(values) ? values : [];
        if (!list.some(function (v) { return String(v).indexOf(',') >= 0; })) return list.join(', ');
        return list.join('\n') + (list.length === 1 ? '\n' : '');
    }

    function statsQuery(days) {
        return new URLSearchParams({ days: String(RANGES.indexOf(days) >= 0 ? days : 7) }).toString();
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

    function formatMs(value) {
        return value == null ? '–' : Number(value).toFixed(1) + ' ms';
    }

    /* The Decisions column: a feature's two most frequent meaningful decisions. */
    function guardText(s, locale) {
        if (!s) return '';
        var d = s.decisions || {};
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

    /* "On 40% acted vs holdout 0% acted per call", or null without a holdout arm. */
    function holdoutText(holdout, t) {
        if (!holdout || !holdout.on || !holdout.holdout) return null;
        function per(arm) {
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

    /* Hook calls, over every feature or only those in `ids`. */
    function callTotal(stats, ids) {
        var features = (stats && stats.features) || {};
        return Object.keys(features).reduce(function (sum, key) {
            if (ids && ids.indexOf(key) < 0) return sum;
            return sum + Math.max(0, (features[key] && features[key].events) || 0);
        }, 0);
    }

    /* How often the features in `ids` acted (stopped, asked or noted). */
    function actedTotal(stats, ids) {
        var features = (stats && stats.features) || {};
        return (ids || []).reduce(function (sum, id) {
            return sum + Math.max(0, (features[id] && features[id].applied) || 0);
        }, 0);
    }

    function describeValue(value) {
        if (value === null || value === undefined) return 'null';
        if (Array.isArray(value)) return '[' + value.map(describeValue).join(', ') + ']';
        if (typeof value === 'object') return '{…}';
        return String(value);
    }

    /* One line per sample: its redacted fields by name. */
    function sampleSummary(sample) {
        var fields = (sample && sample.sample) || {};
        return Object.keys(fields).sort().map(function (key) {
            return key + '=' + describeValue(fields[key]);
        }).join('  ');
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
        TABS: TABS,
        STEPS: STEPS,
        RANGES: RANGES,
        FLAG_KINDS: FLAG_KINDS,
        AGENTS: AGENTS,
        FEATURES: FEATURES,
        TUNING: TUNING,
        ACTION_LABELS: ACTION_LABELS,
        PII_KINDS: PII_KINDS,
        PII_PROMPT_MAX: PII_PROMPT_MAX,
        formatGigabytes: formatGigabytes,
        llmModelOptions: llmModelOptions,
        llmModelLabel: llmModelLabel,
        piiKinds: piiKinds,
        setPIIKind: setPIIKind,
        parseAllowList: parseAllowList,
        formatAllowList: formatAllowList,
        FILE_TONES: FILE_TONES,
        clone: clone,
        stableStringify: stableStringify,
        sameSettings: sameSettings,
        mergeSettings: mergeSettings,
        featureInfo: featureInfo,
        knownFeatures: knownFeatures,
        modeOf: modeOf,
        setMode: setMode,
        setAllModes: setAllModes,
        tabInfo: tabInfo,
        tabOrSetup: tabOrSetup,
        needsLLM: needsLLM,
        protectionBlocked: protectionBlocked,
        protectionToggle: protectionToggle,
        protectionMode: protectionMode,
        activeLLMModel: activeLLMModel,
        llmModelAvailable: llmModelAvailable,
        llmModelStatus: llmModelStatus,
        installState: installState,
        setupSteps: setupSteps,
        stepState: stepState,
        offRecommended: offRecommended,
        normalizePath: normalizePath,
        addProject: addProject,
        removeProject: removeProject,
        projectMode: projectMode,
        setProjectMode: setProjectMode,
        clampKnob: clampKnob,
        statsQuery: statsQuery,
        translate: translate,
        formatInt: formatInt,
        formatMs: formatMs,
        guardText: guardText,
        overridesText: overridesText,
        holdoutText: holdoutText,
        eligibilityTone: eligibilityTone,
        eligibilityLabel: eligibilityLabel,
        callTotal: callTotal,
        actedTotal: actedTotal,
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

    /* The sub-tab to open: ?tab=hooks&hooksTab=… (or hooks_tab), else the
       last one used, else Setup. */
    function initialTab() {
        try {
            var params = new URLSearchParams(global.location.search);
            var fromUrl = params.get('hooksTab') || params.get('hooks_tab');
            if (params.get('tab') === 'hooks' && fromUrl) return tabOrSetup(fromUrl);
        } catch (error) { /* no location */ }
        try {
            return tabOrSetup(global.localStorage.getItem(TAB_STORAGE_KEY));
        } catch (error) { /* no storage */ }
        return 'setup';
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
            // Feature → recommended mode; null when the server has none.
            recommendedModes: null,
            // Kill switch state ({paused, paused_at, by}); null on older servers.
            pause: null,
            // Chat models loaded now, smallest first ([{id, size}]); null
            // when the server does not report them.
            llmModels: null,
            hooksTab: initialTab(),
            stats: null,
            statsDays: 7,
            samples: [],
            samplesFeature: '',
            loading: false,
            saving: false,
            busyAgent: null,
            pausing: false,
            // S7's kinds, prompt and never-hide list, behind "Customize…".
            customizePII: false,
            error: '',
            notice: '',
            unavailable: false,
            newProjectPath: '',
            timer: null,
            _queue: Promise.resolve(),
            _statsRequest: null,

            init() {
                this.$watch('mainTab', (tab) => {
                    if (tab === 'hooks') {
                        this._syncTabToUrl();
                        this.load();
                    }
                });
                if (this.mainTab === 'hooks') {
                    this._syncTabToUrl();
                    this.load();
                }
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
                this.recommendedModes = snapshot.recommended_modes || null;
                this.pause = snapshot.pause || null;
                this.llmModels = Array.isArray(snapshot.llm_models) ? snapshot.llm_models : null;
            },

            // ------------------------------------------------------ sub-tabs

            setHooksTab(tab) {
                if (!tabInfo(tab)) return;
                this.hooksTab = tab;
                try { global.localStorage.setItem(TAB_STORAGE_KEY, tab); } catch (error) { /* private mode */ }
                this._syncTabToUrl();
            },

            _syncTabToUrl() {
                if (this.mainTab !== 'hooks' || !global.history || !global.location) return;
                try {
                    const url = new URL(global.location.href);
                    url.searchParams.delete('hooks_tab');
                    url.searchParams.set('hooksTab', this.hooksTab);
                    global.history.replaceState({}, '', url);
                } catch (error) { /* no URL support */ }
            },

            /* Arrow keys, Home and End move between the sub-tabs. */
            onTabKeydown(event) {
                if (event.altKey || event.ctrlKey || event.metaKey) return;
                const ids = TABS.map((tab) => tab.id);
                const index = ids.indexOf(this.hooksTab);
                let next;
                if (event.key === 'ArrowRight') next = (index + 1) % ids.length;
                else if (event.key === 'ArrowLeft') next = (index - 1 + ids.length) % ids.length;
                else if (event.key === 'Home') next = 0;
                else if (event.key === 'End') next = ids.length - 1;
                else return;
                event.preventDefault();
                this.setHooksTab(ids[next]);
                const button = global.document && global.document.getElementById('hooks-tab-' + ids[next]);
                if (button) button.focus();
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
                    const response = await fetch(API + '/stats?' + statsQuery(this.statsDays),
                        { signal: request.signal });
                    if (response.ok && !request.signal.aborted) this.stats = await response.json();
                } catch (error) {
                    // Stats are secondary: keep the last ones and stay quiet.
                }
                // Settings, pause (menu bar, `wardex hooks pause`), install
                // state and loaded models change outside this page: take the
                // server's settings and keep unsaved edits on top of them.
                try {
                    if (this.loaded) {
                        const snapshot = await this._request('GET', '');
                        if (!this.saving && !sameSettings(snapshot.settings, this.loaded)) {
                            const edited = this.draft && !sameSettings(this.draft, this.loaded);
                            this.draft = edited
                                ? mergeSettings(snapshot.settings, this.loaded, this.draft)
                                : clone(snapshot.settings);
                            this.loaded = clone(snapshot.settings);
                        }
                        this._applyMeta(snapshot);
                    }
                } catch (error) {
                    // Keep the last state.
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
                    // The server's current settings, not this page's copy,
                    // which may be stale.
                    let settings = clone(this.loaded);
                    try {
                        settings = clone((await this._request('GET', '')).settings);
                    } catch (error) {
                        // Fall back to the copy this page has.
                    }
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
                let settings = clone(this.draft);
                try {
                    const server = (await this._request('GET', '')).settings;
                    settings = mergeSettings(server, this.loaded, this.draft);
                } catch (error) {
                    // Save the draft as it is.
                }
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
            hasPause() { return !!this.pause; },
            paused() { return !!(this.pause && this.pause.paused); },
            // ------------------------------------------------- Setup: steps

            steps() { return setupSteps(this.loaded); },
            hasStep(step) { return this.steps().indexOf(step) >= 0; },
            stepState(step) {
                return stepState(step, {
                    settings: this.draft,
                    paused: this.paused(),
                    agents: this.agents,
                    llmModels: this.llmModels,
                });
            },
            stepStateLabel(step) { return tr('agent_hooks.step.' + this.stepState(step)); },
            enableSubtitle() {
                const state = this.stepState('enable');
                if (state === 'attention') return tr('agent_hooks.step.enable.paused.sub');
                return tr(state === 'done' ? 'agent_hooks.step.enable.on' : 'agent_hooks.step.enable.off');
            },
            /* The kill switch: pause or resume every hook at once. It is a
               marker file next to the settings, not a setting. */
            async setPaused(value) {
                if (this.pausing) return;
                this.pausing = true;
                try {
                    this._applyMeta(await this._request('POST', '/pause', { paused: !!value }));
                    this.error = '';
                } catch (err) {
                    this.error = err.message;
                } finally {
                    this.pausing = false;
                }
            },
            llmModelStatus() {
                const status = llmModelStatus(this.llmModels, this.llmModel());
                return translate(tr, 'agent_hooks.step.model.' + status.key, { model: status.model });
            },

            // ------------------------------------------- Setup: protections

            protectionOn(info) { return protectionToggle(this.mode(info.id)).on; },
            measuring(info) { return protectionToggle(this.mode(info.id)).measuring; },
            blocked(info) { return protectionBlocked(this.draft, info); },
            setProtection(info, on) {
                if (this.blocked(info)) return Promise.resolve();
                return this.setFeatureMode(info.id, protectionMode(!!on));
            },
            /* The note under a protection: why it cannot act, or what it
               misses without the local model. */
            protectionNote(info) {
                if (this.blocked(info)) return tr('agent_hooks.protection.needs_llm');
                if (info.id === PII_FEATURE && this.supportsLLM() && !this.llmEnabled()) {
                    return tr('agent_hooks.protection.pii.needs_llm');
                }
                return '';
            },
            /* S7's own settings show only while its switch is on. */
            showPIISettings(info) {
                return info.id === PII_FEATURE && this.hasPII() && this.protectionOn(info) && this.customizePII;
            },
            canCustomizePII(info) {
                return info.id === PII_FEATURE && this.hasPII() && this.protectionOn(info);
            },
            /* "S1 · PreToolUse · Bash · Recommended: On · Needs the local model…" */
            modeSublabel(info) {
                const parts = [info.code, info.event];
                const recommended = this.recommendedNote(info);
                if (recommended) parts.push(recommended);
                if (this.blocked(info)) parts.push(tr('agent_hooks.modes.needs_llm'));
                return parts.join(' · ');
            },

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
            /* Knobs of the features the server has. */
            tuningRows() {
                return TUNING.filter((row) => this.hasFeature(row.feature) && !!featureInfo(row.feature));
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
            /* The model picker saves at once, like a switch. */
            setLLMModel(value) {
                const model = String(value || '').trim();
                return this.update((s) => { s.llm = Object.assign({}, s.llm, { model }); });
            },
            llmModel() { return (this.draft && this.draft.llm && this.draft.llm.model) || ''; },
            llmModelOptions() { return llmModelOptions(this.llmModels, this.llmModel()); },
            llmModelLabel(option) { return llmModelLabel(option, tr); },
            /* Full label of the chosen model (the select may cut it short). */
            llmModelSelectedLabel() {
                const model = this.llmModel();
                return this.llmModelLabel(this.llmModelOptions().find((option) => option.value === model));
            },
            /* The server reports loaded models and none is loaded. */
            setLLMMaxTokens(value) {
                if (!this.draft) return;
                const tokens = Math.min(4096, Math.max(16, Math.round(Number(value) || 0)));
                this.draft.llm = Object.assign({}, this.draft.llm, { max_tokens: tokens });
            },
            setAgentEnabled(key, value) {
                return this.update((s) => { s.agents = Object.assign({}, s.agents, { [key]: !!value }); });
            },
            setFeatureMode(feature, value) { return this.update((s) => setMode(s, feature, value)); },
            /* Every feature to one mode; the local-model ones stay as they
               are while that tier is off. */
            setAll(value) {
                if (MODES.indexOf(value) < 0) return Promise.resolve();
                return this.update((s) => setAllModes(s, value));
            },
            hasRecommended() { return !!this.recommendedModes; },
            recommendedOf(feature) { return (this.recommendedModes && this.recommendedModes[feature]) || null; },
            /* Features whose saved mode is not the recommended one. */
            offRecommended() {
                return offRecommended(this.loaded, this.recommendedModes, this.features());
            },
            offRecommendedCodes() {
                return this.offRecommended().map((info) => info.code).join(', ');
            },
            resetHint() {
                const codes = this.offRecommendedCodes();
                return codes
                    ? translate(tr, 'agent_hooks.features.reset.some', { codes })
                    : tr('agent_hooks.features.reset.none');
            },
            /* Every feature back to its recommended mode, on the server.
               The master switch, knobs and projects stay as they are, and so
               do knob edits waiting for Apply. */
            resetModes() {
                const codes = this.offRecommendedCodes();
                if (!codes || !this.recommendedModes) return Promise.resolve();
                const message = tr('agent_hooks.features.reset.confirm.title') + '\n\n'
                    + translate(tr, 'agent_hooks.features.reset.confirm.message', { codes });
                if (global.confirm && !global.confirm(message)) return Promise.resolve();
                this._queue = this._queue.then(async () => {
                    this.saving = true;
                    try {
                        const snapshot = await this._request('POST', '/reset-modes');
                        this.draft = this.hasPendingChanges()
                            ? mergeSettings(snapshot.settings, this.loaded, this.draft)
                            : clone(snapshot.settings);
                        this.loaded = clone(snapshot.settings);
                        this._applyMeta(snapshot);
                        this.error = '';
                        this.notice = tr('agent_hooks.notice.modes_reset');
                    } catch (err) {
                        this.error = err.message;
                    } finally {
                        this.saving = false;
                    }
                });
                return this._queue;
            },
            /* "Recommended: On" when the feature's mode differs from it. */
            recommendedNote(info) {
                const recommended = this.recommendedOf(info.id);
                if (!recommended || recommended === this.mode(info.id)) return '';
                return translate(tr, 'agent_hooks.feature.recommended', {
                    mode: tr('agent_hooks.mode.' + recommended),
                });
            },
            setAction(feature, value) {
                return this.update((s) => {
                    if (s.features && s.features[feature]) s.features[feature] = Object.assign({}, s.features[feature], { action: value });
                });
            },
            // ------------------------------------------------- S7 settings

            hasPII() { return this.hasFeature(PII_FEATURE) && knownFeatures(this.loaded).some((info) => info.id === PII_FEATURE); },
            piiKinds(llm) { return PII_KINDS.filter((kind) => kind.llm === !!llm); },
            piiKindOn(kind) { return piiKinds(this.draft).indexOf(kind) >= 0; },
            piiKindLocked(kind) {
                const kinds = piiKinds(this.draft);
                return kinds.length === 1 && kinds[0] === kind;
            },
            piiKindLabel(kind) { return tr('agent_hooks.pii.kind.' + kind); },
            setPIIKind(kind, on) {
                if (on === this.piiKindOn(kind) || (!on && this.piiKindLocked(kind))) return Promise.resolve();
                return this.update((s) => setPIIKind(s, kind, on));
            },
            piiFlag(key) {
                const config = this.draft && this.draft.features && this.draft.features[PII_FEATURE];
                return !config || config[key] !== false;
            },
            setPIIFlag(key, value) {
                if (key !== 'gateway' && key !== 'restore') return Promise.resolve();
                return this.update((s) => {
                    if (s.features && s.features[PII_FEATURE]) {
                        s.features[PII_FEATURE] = Object.assign({}, s.features[PII_FEATURE], { [key]: !!value });
                    }
                });
            },
            piiPrompt() {
                const config = this.draft && this.draft.features && this.draft.features[PII_FEATURE];
                return (config && config.custom_prompt) || '';
            },
            /* Draft only: saved with Apply. */
            setPIIPrompt(value) {
                if (!this.hasFeature(PII_FEATURE)) return;
                const text = String(value == null ? '' : value).slice(0, PII_PROMPT_MAX);
                this.draft.features[PII_FEATURE] = Object.assign({}, this.draft.features[PII_FEATURE], { custom_prompt: text });
            },
            piiPromptCount() { return this.piiPrompt().length + '/' + PII_PROMPT_MAX; },
            piiAllowText() {
                const config = this.draft && this.draft.features && this.draft.features[PII_FEATURE];
                return formatAllowList(config && config.allow);
            },
            /* Draft only: saved with Apply. */
            setPIIAllow(text) {
                if (!this.hasFeature(PII_FEATURE)) return;
                this.draft.features[PII_FEATURE] = Object.assign({}, this.draft.features[PII_FEATURE], { allow: parseAllowList(text) });
            },

            setKnob(feature, key, value) {
                if (!this.hasFeature(feature)) return;
                this.draft.features[feature] = Object.assign({}, this.draft.features[feature], { [key]: clampKnob(value) });
            },

            // ------------------------------------------------------- agents

            installStatus(agent) { return this.agents[agent.install] || null; },
            agentState(agent) { return installState(this.installStatus(agent)); },
            agentPath(agent) {
                const status = this.installStatus(agent);
                return (status && status.path) || '';
            },
            agentStateLabel(agent) {
                const state = this.agentState(agent);
                if (state === 'reinstall') return tr('agent_hooks.agent.reinstall_needed');
                return tr(state === 'installed' ? 'agent_hooks.agent.installed' : 'agent_hooks.agent.not_installed');
            },
            /* Install, Reinstall (some hooks are missing) or Remove. */
            agentActionLabel(agent) {
                if (this.busyAgent === agent.install) return tr('agent_hooks.agent.working');
                const state = this.agentState(agent);
                if (state === 'installed') return tr('agent_hooks.agent.remove');
                return tr(state === 'reinstall' ? 'agent_hooks.agent.reinstall' : 'agent_hooks.agent.install');
            },
            agentHint(agent) { return tr('agent_hooks.agent.' + agent.install + '.hint'); },
            async toggleInstall(agent) {
                if (this.busyAgent !== null) return;
                // A partial install is repaired, not removed.
                const install = this.agentState(agent) !== 'installed';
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
            decisions(info) { return guardText(this.featureStats(info.id), this.locale()); },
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
            /* "N checks · M stopped, asked or noted." over the known features. */
            totalLine() {
                const ids = this.features().map((info) => info.id);
                const calls = callTotal(this.stats, ids);
                if (!calls) return tr('agent_hooks.effect.empty');
                return translate(tr, 'agent_hooks.effect.total.protection', {
                    calls: formatInt(calls, this.locale()),
                    acted: formatInt(actedTotal(this.stats, ids), this.locale()),
                });
            },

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
            sampleSummary(sample) { return sampleSummary(sample); },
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
