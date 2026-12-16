/* OWRT Hub version selector — standalone, release-independent widget.
 *
 * Injected by nginx (sub_filter) so it survives install/rollback of any Hub
 * release, including old releases that have no selector of their own. It talks
 * to the bootstrap selector service (vps/hub_selector.py) at /api/hub-update
 * (proxied to 127.0.0.1:8089).
 *
 * One container `hub-version-controls`, strict order:
 *   (a) «Установлена v202-r10»  (b) «Выбрать версию…»  (c) block действия
 *
 * On every release it first hides any release-native update UI
 * ([data-hub-update] / #hubUpdateNotice / #hubVersionDock) so this is the only
 * version/update control on screen.
 */
(function () {
  'use strict';

  var API = '/api/hub-update';
  var ACTIVE = ['starting', 'installing', 'restarting', 'rollback'];
  var POLL_MS = 60000;
  var BUSY_MS = 2000;

  // --- Suppress release-native update UI so only this widget remains. ---
  function suppressNative() {
    var buttons = document.querySelectorAll('[data-hub-update]');
    for (var i = 0; i < buttons.length; i++) {
      buttons[i].hidden = true;
      buttons[i].style.display = 'none';
    }
    var ids = ['hubUpdateNotice', 'hubVersionDock'];
    for (var j = 0; j < ids.length; j++) {
      var node = document.getElementById(ids[j]);
      if (node) {
        node.hidden = true;
        node.style.display = 'none';
      }
    }
  }

  var state = null;
  var csrf = '';
  var selectedTag = '';
  var loading = false;
  var stopped = false;
  var timer = null;
  var ownJobId = '';

  var group, currentEl, versionMenu, actionsEl, stateEl, actionEl, refreshEl, detailEl, detailBodyEl;

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function mount() {
    var host = document.querySelector('.hubShellTopbar')
      || document.querySelector('.desktopHeaderTop')
      || document.querySelector('.top .brand');
    if (!host) return false;

    group = el('div', 'hub-version-controls');
    group.setAttribute('role', 'group');
    group.setAttribute('aria-label', 'Версия панели Hub и обновление');

    // (a) status
    var status = el('span', 'hub-version-status');
    status.appendChild(el('span', 'hub-version-status-label', 'Установлена '));
    currentEl = el('strong', 'hub-version-current', '…');
    status.appendChild(currentEl);
    group.appendChild(status);

    stateEl = el('span', 'hub-version-state');
    stateEl.setAttribute('aria-live', 'polite');
    group.appendChild(stateEl);

    // (b) selector
    versionMenu = el('details', 'hub-version-menu');
    versionMenu.append(
      el('summary', 'hub-version-select', 'Выбрать версию'),
      el('div', 'hub-version-options')
    );
    group.appendChild(versionMenu);

    // (c) block действия
    actionsEl = el('div', 'hub-version-actions');
    actionEl = el('button', 'hub-version-action', 'Обновить');
    actionEl.type = 'button';
    actionEl.hidden = true;
    refreshEl = el('button', 'hub-version-refresh', '↻');
    refreshEl.type = 'button';
    refreshEl.title = 'Обновить список версий';
    refreshEl.setAttribute('aria-label', 'Обновить список версий');
    actionsEl.appendChild(actionEl);
    actionsEl.appendChild(refreshEl);
    group.appendChild(actionsEl);

    // collapsible technical detail for errors
    detailEl = el('details', 'hub-version-detail');
    detailEl.hidden = true;
    detailEl.appendChild(el('summary', '', 'Подробности'));
    detailBodyEl = el('div', 'hub-version-detail-body');
    detailEl.appendChild(detailBodyEl);
    group.appendChild(detailEl);

    host.appendChild(group);
    host.classList.add('hub-version-host');
    group.hidden = true; // shown only after the first authorized snapshot
    return true;
  }

  function releaseTag(release) { return String(release && release.tag ? release.tag : ''); }
  function releaseSequence(release) {
    if (release && typeof release.sequence === 'number') return release.sequence;
    var m = releaseTag(release).match(/^v([0-9]+)-r([0-9]+)$/);
    return m ? parseInt(m[1], 10) * 10000 + parseInt(m[2], 10) : 0;
  }
  function currentSequence() {
    if (state && typeof state.current_sequence === 'number') return state.current_sequence;
    var m = String(state && state.current_version || '').match(/v([0-9]+)/);
    var versionNum = m ? parseInt(m[1], 10) : 0;
    var rel = parseInt((state && state.current_release) || 1, 10) || 1;
    return versionNum * 10000 + rel;
  }
  function findRelease(tag) {
    return (Array.isArray(state && state.releases) ? state.releases : []).find(function (r) {
      return releaseTag(r) === tag;
    });
  }
  function versionLabel(version, release) { return (version || '—') + '-r' + (release || 1); }

  function setStateText(text, kind, detail) {
    stateEl.textContent = '';
    if (kind === 'available' && text) {
      var match = String(text).match(/^(Доступно обновление:?)\s*(.*)$/);
      if (match) {
        stateEl.appendChild(el('span', 'hub-version-state-label', match[1]));
        stateEl.appendChild(document.createTextNode(' '));
        stateEl.appendChild(el('strong', 'hub-version-state-version', match[2]));
      } else stateEl.textContent = text;
    } else stateEl.textContent = text || '';
    stateEl.dataset.kind = kind || '';
    if (detail) {
      detailEl.hidden = false;
      detailBodyEl.textContent = detail;
    } else {
      detailEl.hidden = true;
      detailBodyEl.textContent = '';
    }
  }

  // The primary action button depends on (i) a selected version, or (ii) the
  // latest channel when nothing is selected.
  function updateAction() {
    if (!actionEl) return;
    var tag = selectedTag;
    var release = tag ? findRelease(tag) : null;
    if (tag && release) {
      var seq = releaseSequence(release);
      var current = currentSequence();
      if (release.installed || (seq > 0 && seq === current)) {
        actionEl.hidden = false;
        actionEl.disabled = true;
        actionEl.textContent = 'Уже установлена';
        actionEl.dataset.mode = 'installed';
        actionEl.classList.remove('is-rollback');
      } else if (release.available === false) {
        actionEl.hidden = true;
      } else if (seq > current) {
        actionEl.hidden = false;
        actionEl.disabled = false;
        actionEl.textContent = 'Обновить';
        actionEl.dataset.mode = 'tag';
        actionEl.dataset.tag = tag;
        actionEl.classList.remove('is-rollback');
      } else {
        actionEl.hidden = false;
        actionEl.disabled = false;
        actionEl.textContent = 'Откатить на ' + tag;
        actionEl.dataset.mode = 'tag';
        actionEl.dataset.tag = tag;
        actionEl.classList.add('is-rollback');
      }
    } else if (state && state.available) {
      actionEl.hidden = false;
      actionEl.disabled = false;
      actionEl.textContent = 'Обновить';
      actionEl.dataset.mode = 'latest';
      actionEl.classList.remove('is-rollback');
    } else {
      actionEl.hidden = true;
    }
  }

  function renderSelector() {
    if (!state || !versionMenu) return;
    if (currentEl) currentEl.textContent = versionLabel(state.current_version, state.current_release);
    var releases = Array.isArray(state.releases) ? state.releases : [];
    var previous = selectedTag || '';
    var summary = versionMenu.firstElementChild;
    var list = versionMenu.lastElementChild;
    var options = document.createDocumentFragment();
    var restored = false;
    releases.forEach(function (release) {
      var tag = releaseTag(release);
      if (!tag) return;
      var suffix = release.installed ? ' (уже установлена)' : (release.available === false ? ' (недоступна)' : '');
      var option = el('button', '', tag + suffix);
      option.type = 'button';
      option.dataset.tag = tag;
      option.disabled = release.available === false;
      if (option.disabled && release.reason) option.title = release.reason;
      if (tag === previous) {
        restored = true;
        option.setAttribute('aria-current', 'true');
      }
      options.appendChild(option);
    });
    if (!restored) selectedTag = '';
    summary.textContent = selectedTag || 'Выбрать версию';
    if (!releases.length) {
      options.appendChild(el('p', '', state.releases_error ? 'Список версий недоступен'
        : (state.listing ? 'Загружается список версий…' : 'Версии пока не найдены')));
    }
    var next = list.cloneNode(false);
    next.appendChild(options);
    if (!list.isEqualNode(next)) list.replaceChildren(...next.childNodes);
    updateAction();
  }

  function render() {
    if (!state) return;
    if (group) group.hidden = false;
    group.parentElement.classList.add('hub-version-ready');
    renderSelector();
    var job = state.job || {};
    var busy = ACTIVE.indexOf(job.status) !== -1;
    var failed = job.status === 'failed';
    var terminalOwn = ownJobId && job.id === ownJobId && !busy
      && (job.status === 'succeeded' || job.status === 'failed');

    updateElState();

    if (busy) {
      setStateText(job.message || 'Обновляется…', 'busy');
    } else if (terminalOwn && job.status === 'succeeded') {
      ownJobId = '';
      selectedTag = '';
      setStateText(job.message || 'Панель обновлена.', 'succeeded');
      // The selector service (8089) does not restart with the Hub, so it already
      // reports the new identity — refresh in place, no page reload.
      setTimeout(function () { if (!loading && !stopped) request(); }, 800);
    } else if (terminalOwn && job.status === 'failed') {
      ownJobId = '';
      setStateText(job.message || 'Обновление не выполнено.', 'failed', job.detail || '');
    } else if (state.error) setStateText(state.error, 'failed');
    else if (state.source_incompatible) setStateText(state.notice, 'notice');
    else if (state.checking) setStateText('Проверяется наличие обновлений…', 'checking');
    else if (state.available) setStateText('Доступно обновление: ' + state.remote_version + '-r' + (state.remote_release || 1), 'available');
    else if (state.checked && !failed) setStateText('Установлена последняя версия', 'current');
    else if (failed) setStateText(job.message, 'failed', job.detail || '');
    else setStateText('', '');
  }

  // Latest-channel state text (independent of the selected tag).
  function updateElState() {
    var job = state.job || {};
    var busy = ACTIVE.indexOf(job.status) !== -1;
    var failed = job.status === 'failed';
    if (busy) {
      stateEl.dataset.state = 'busy';
    } else if (state.checking) {
      stateEl.dataset.state = 'checking';
    } else if (state.error) {
      stateEl.dataset.state = 'error';
    } else if (state.source_incompatible) {
      stateEl.dataset.state = 'unavailable';
    } else if (state.available) {
      stateEl.dataset.state = 'available';
    } else if (state.checked && !failed) {
      stateEl.dataset.state = 'current';
    } else {
      stateEl.dataset.state = 'checking';
    }
  }

  function request(action, payload) {
    var controller = new AbortController();
    var timeout = setTimeout(function () { controller.abort(); }, 10000);
    return fetch(API + (action ? '/' + action : ''), {
      cache: 'no-store',
      credentials: 'same-origin',
      signal: controller.signal,
      method: action ? 'POST' : 'GET',
      headers: action ? { 'Content-Type': 'application/json', 'X-Hub-Update-CSRF': csrf } : undefined,
      body: action ? JSON.stringify(payload || {}) : undefined
    }).then(function (response) {
      if (response.status === 401 || response.status === 403) {
        stopped = true;
        if (group.parentElement) {
          group.parentElement.classList.add('hub-version-ready');
          group.remove();
        }
      }
      return response.json().then(function (data) {
        if (!response.ok || !data.ok) throw new Error(data.error || 'Не удалось связаться с панелью.');
        state = data; csrf = data.csrf; render();
      });
    }).finally(function () { clearTimeout(timeout); });
  }

  function failure(error) {
    if (group.parentElement) group.parentElement.classList.add('hub-version-ready');
    setStateText(error && error.message ? error.message : 'Не удалось связаться с селектором версий.', 'failed');
  }

  function schedule() {
    clearTimeout(timer);
    if (!stopped && !document.hidden) {
      var busy = state && ACTIVE.indexOf((state.job || {}).status) !== -1;
      timer = setTimeout(load, busy || state?.checking ? BUSY_MS : POLL_MS);
    }
  }

  function load() {
    if (loading || stopped || document.hidden) return;
    loading = true;
    request().catch(failure).finally(function () { loading = false; schedule(); });
  }

  function confirmAction(candidate) {
    var remoteLabel = (candidate.remote_version || '') + '-r' + (candidate.remote_release || 1);
    var isRollback = Boolean(candidate.rollback);
    if (candidate.retry_available) return window.confirm('Повторить незавершённое обновление панели VPS?');
    if (isRollback) return window.confirm('Действительно откатить панель VPS до сборки ' + remoteLabel + ' (' + candidate.tag + ')?');
    if (candidate.tag) return window.confirm('Действительно установить панель VPS версии ' + remoteLabel + ' (' + candidate.tag + ')?');
    return window.confirm('Действительно обновить панель VPS до последней доступной сборки ' + remoteLabel + '?');
  }

  function startJob(payload) {
    return request('start', payload).then(function () {
      if (state && state.job && state.job.id) ownJobId = state.job.id;
    });
  }

  suppressNative();
  if (!mount()) return;

  versionMenu.addEventListener('click', function (event) {
    var option = event.target.closest('button[data-tag]');
    if (!option || option.disabled) return;
    selectedTag = option.dataset.tag;
    versionMenu.open = false;
    renderSelector();
    versionMenu.firstElementChild.focus();
  });

  versionMenu.addEventListener('keydown', function (event) {
    if (event.key !== 'Escape' || !versionMenu.open) return;
    versionMenu.open = false;
    versionMenu.firstElementChild.focus();
  });

  refreshEl.addEventListener('click', function () {
    if (loading || (state && ACTIVE.indexOf((state.job || {}).status) !== -1)) return;
    loading = true;
    refreshEl.disabled = true;
    request('list').catch(failure).finally(function () { loading = false; refreshEl.disabled = false; schedule(); });
  });

  actionEl.addEventListener('click', function () {
    if (loading || actionEl.disabled || (state && ACTIVE.indexOf((state.job || {}).status) !== -1)) return;
    var mode = actionEl.dataset.mode || '';
    if (mode === 'latest') {
      loading = true;
      if (!confirmAction({ remote_version: state.remote_version, remote_release: state.remote_release, retry_available: state.retry_available })) {
        loading = false;
        return;
      }
      startJob({ revision: state.remote_revision }).catch(failure).finally(function () { loading = false; schedule(); });
      return;
    }
    var tag = actionEl.dataset.tag || selectedTag || '';
    var release = tag ? findRelease(tag) : null;
    if (mode !== 'tag' || !tag || !release || release.installed || release.available === false) return;
    var rollback = releaseSequence(release) > 0 && releaseSequence(release) < currentSequence();
    loading = true;
    actionEl.disabled = true;
    request('select', { tag: tag }).then(function () {
      if (!confirmAction({
        tag: state.selected_tag || tag,
        rollback: rollback,
        remote_version: state.remote_version,
        remote_release: state.remote_release,
        retry_available: false
      })) return;
      return startJob({ tag: tag });
    }).catch(failure).finally(function () { loading = false; actionEl.disabled = false; schedule(); });
  });

  document.addEventListener('visibilitychange', function () {
    clearTimeout(timer);
    if (!document.hidden) load();
  });
  window.addEventListener('pagehide', function () { clearTimeout(timer); });
  window.addEventListener('pageshow', load);

  load();
})();
