// The shell's own pages: first-run setup and server status.
//
// The Rust side sends one object, the "shell state", on request
// (`shell_state`) and again whenever something changes (`shell-state`
// event). Everything on screen is derived from it. The functions in the
// first half are pure and are tested without a browser
// (apps/wardex-desktop/tests/test_shell_ui.py).

(function (root) {
  'use strict';

  /** Fill `{name}` placeholders. */
  function format(text, params) {
    return String(text).replace(/\{(\w+)\}/g, function (whole, name) {
      return params && params[name] !== undefined && params[name] !== null
        ? String(params[name])
        : whole;
    });
  }

  function translator(strings) {
    return function (key, params) {
      var text = strings && Object.prototype.hasOwnProperty.call(strings, key) ? strings[key] : key;
      return format(text, params);
    };
  }

  var ACCESS_PROBLEM = /permission denied|operation not permitted|permissionerror/i;
  var PORT_PROBLEM = /^port \d+ in use|port must be a number/i;

  /** What the status page shows for a shell state. */
  function statusModel(state, t) {
    var server = state.server || {};
    var name = server.state || 'stopped';
    var conflict = name === 'failed' ? state.conflict : null;
    var message = name === 'failed' ? server.message || '' : '';
    var tail = state.log_tail || '';

    if (conflict) {
      var pid = conflict.pid
        ? t('status.pid.known', { pid: conflict.pid })
        : t('status.pid.unknown');
      message = t(conflict.is_wardex ? 'status.port_conflict.wardex' : 'status.port_conflict.other', {
        port: server.port,
        pid: pid,
      });
    }

    var badges = {
      stopped: ['', '■'],
      starting: ['busy', ''],
      stopping: ['busy', ''],
      running: ['ok', '✓'],
      unresponsive: ['warn', '!'],
      failed: ['bad', '!'],
    };
    var badge = badges[name] || badges.stopped;
    var bodyKey = 'status.body.' + name;
    var hasBody = name === 'stopped' || name === 'starting' || name === 'unresponsive' || name === 'running';
    var troubled = name === 'failed' || name === 'unresponsive';

    return {
      badgeClass: badge[0],
      badgeText: badge[1],
      title: t('status.title.' + name),
      body: hasBody ? t(bodyKey) : '',
      message: message,
      showStart: name === 'stopped' || name === 'failed',
      showForce: troubled,
      showStop: name === 'starting' || name === 'unresponsive',
      showOpenDashboard: name === 'running',
      showPortForm: name === 'failed' && (Boolean(conflict) || PORT_PROBLEM.test(server.message || '')),
      showLog: troubled,
      logText: tail || t('status.log.empty'),
      showAccessHint: name === 'failed' && ACCESS_PROBLEM.test(message + '\n' + tail),
    };
  }

  /** Which first-run screen to show. */
  function welcomeStep(state, current) {
    if (state.setup_done) return 'complete';
    return current === 'setup' ? 'setup' : 'intro';
  }

  var api = { format: format, translator: translator, statusModel: statusModel, welcomeStep: welcomeStep };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  root.WardexShell = api;

  if (!root.document || !root.__TAURI__) return;

  // --- the page -------------------------------------------------------------

  var invoke = root.__TAURI__.core.invoke;
  var listen = root.__TAURI__.event.listen;
  var doc = root.document;
  var $ = function (id) { return doc.getElementById(id); };

  var state = null;
  var t = translator({});
  var step = 'intro';
  var formFilled = false;
  var busy = false;

  function show(el, visible) { el.hidden = !visible; }

  function setError(el, text) {
    el.textContent = text || '';
    show(el, Boolean(text));
  }

  function errorText(err) {
    return typeof err === 'string' ? err : (err && err.message) || String(err);
  }

  function renderWelcome() {
    step = welcomeStep(state, step);
    doc.querySelectorAll('#welcome [data-step]').forEach(function (section) {
      show(section, section.dataset.step === step);
    });
    if (!formFilled) {
      $('port').value = state.welcome.port;
      $('model-dir').value = state.welcome.model_dir;
      $('api-key').value = state.welcome.api_key;
      formFilled = true;
    }
    $('settings-path').textContent = t('welcome.settings_path', { path: state.welcome.settings_path });
    $('toggle-key').textContent = t($('api-key').type === 'password' ? 'welcome.api_key.show' : 'welcome.api_key.hide');
    $('start').textContent = t(busy ? 'welcome.starting' : 'welcome.start');
    $('start').disabled = busy;
    var running = state.server.state === 'running';
    $('complete-text').textContent = t(running ? 'welcome.complete.running' : 'welcome.complete.starting', {
      url: state.server.url,
    });
  }

  function renderStatus() {
    var model = statusModel(state, t);
    var badge = $('status-badge');
    badge.className = 'badge ' + model.badgeClass;
    badge.textContent = model.badgeText;
    $('status-title').textContent = model.title;
    $('status-body').textContent = model.body;
    show($('status-body'), Boolean(model.body));
    setError($('status-message'), model.message);
    show($('status-hint'), model.showAccessHint);
    show($('port-form'), model.showPortForm);
    if (model.showPortForm && !$('new-port').value) $('new-port').value = state.server.port;
    show($('btn-dashboard'), model.showOpenDashboard);
    show($('btn-start'), model.showStart);
    show($('btn-force'), model.showForce);
    show($('btn-stop'), model.showStop);
    show($('log-box'), model.showLog);
    $('log-tail').textContent = model.logText;
    $('version').textContent = 'Wardex ' + state.version;
    ['btn-start', 'btn-force', 'btn-stop'].forEach(function (id) { $(id).disabled = busy; });
  }

  function render() {
    if (!state) return;
    t = translator(state.strings);
    doc.documentElement.lang = state.lang;
    doc.querySelectorAll('[data-i18n]').forEach(function (el) {
      el.textContent = t(el.dataset.i18n);
    });
    var welcome = state.view === 'welcome';
    show($('welcome'), welcome);
    show($('status'), !welcome);
    if (welcome) renderWelcome(); else renderStatus();
  }

  function refresh() {
    return invoke('shell_state').then(function (next) {
      state = next;
      render();
    });
  }

  /** Run a command with the buttons disabled; show a failure in `errorEl`. */
  function act(command, args, errorEl) {
    if (busy) return Promise.resolve();
    busy = true;
    setError(errorEl, '');
    render();
    return invoke(command, args || {})
      .catch(function (err) { setError(errorEl, errorText(err)); })
      .then(function () {
        busy = false;
        return refresh();
      });
  }

  $('get-started').addEventListener('click', function () {
    step = 'setup';
    render();
    $('port').focus();
  });

  $('browse').addEventListener('click', function () {
    invoke('pick_model_dir').then(function (picked) {
      if (picked) $('model-dir').value = picked;
    });
  });

  $('toggle-key').addEventListener('click', function () {
    var field = $('api-key');
    field.type = field.type === 'password' ? 'text' : 'password';
    render();
  });

  $('generate-key').addEventListener('click', function () {
    invoke('generate_key').then(function (key) {
      $('api-key').value = key;
      $('api-key').type = 'text';
      render();
    });
  });

  $('setup-form').addEventListener('submit', function (event) {
    event.preventDefault();
    act('welcome_start', {
      port: $('port').value,
      modelDir: $('model-dir').value,
      apiKey: $('api-key').value,
    }, $('setup-error'));
  });

  $('open-dashboard').addEventListener('click', function () { invoke('open_dashboard'); });
  $('btn-dashboard').addEventListener('click', function () { invoke('open_dashboard'); });
  $('btn-start').addEventListener('click', function () { act('server_start', null, $('action-error')); });
  $('btn-stop').addEventListener('click', function () { act('server_stop', null, $('action-error')); });
  $('btn-force').addEventListener('click', function () { act('server_force_restart', null, $('action-error')); });
  $('btn-log').addEventListener('click', function () { invoke('open_log'); });
  $('port-form').addEventListener('submit', function (event) {
    event.preventDefault();
    act('use_port_and_start', { port: $('new-port').value }, $('action-error'));
  });

  listen('shell-state', function (event) {
    state = event.payload;
    render();
  });
  doc.addEventListener('visibilitychange', function () {
    if (!doc.hidden) refresh();
  });
  refresh();
})(typeof window !== 'undefined' ? window : globalThis);
