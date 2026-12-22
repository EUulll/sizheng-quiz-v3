(function () {
  'use strict';

  var ROUTES = ['/', '/wrong', '/wrong/redo', '/exam', '/exam/take'];
  var EXAM_RESULT_RE = /^\/exam\/result\/(e_[0-9a-f]{12})$/;
  var EXAM_ID_RE = /^e_[0-9a-f]{12}$/;
  var PENDING_KEY = 'sz_quiz_pending_v1';
  var REQUIRED_STREAK = 3;
  var EXAM_TIME_OPTIONS = [30, 45, 60, 90, 120];
  var EXAM_SINGLE_OPTIONS = [0, 10, 20, 30, 50];
  var EXAM_MULTI_OPTIONS = [0, 10, 20, 30, 50];
  var BANK_STORAGE_KEY = 'sz_quiz_bank_v1';
  var REDO_LIMIT_OPTIONS = [10, 20, 50, 0];
  var REDO_SCOPE_OPTIONS = [['all', '全部'], ['exam', '考试'], ['practice', '练习']];
  var EXAM_SAVE_DEBOUNCE_MS = 350;

  var state = {
    boot: null,
    bank: null,
    banks: [],
    catalog: [],
    byId: new Map(),
    orderedIds: [],
    orderIndex: new Map(),
    wrongCount: 0,
    wrongCounts: null,
    answerTotal: 0,
    route: null,
    navSeq: 0,
    q: null,
    redo: null,
    redoPhase: 'loading',
    redoTargetQid: null,
    redoPrefetch: null,
    redoSummary: false,
    redoSummaryCounts: null,
    summary: false,
    wrongState: { phase: 'idle' },
    wrongTab: 'exam',
    wrongScope: 'all',
    wrongLimit: 20,
    wrongBook: { phase: 'idle', data: null, refreshing: false, error: null, busy: {}, actionError: null, startingRedo: false, startError: null },
    firstTipVisible: false,
    examForm: null,
    examHome: {
      phase: 'idle',
      active: null,
      deadlineLocal: 0,
      finalizedId: null,
      history: [],
      historyLoaded: false,
      activeError: null,
      historyError: null,
      notice: null,
      submitting: false
    },
    examTake: null,
    examResult: { phase: 'idle', id: null, exam: null, filter: null },
    examFlash: null
  };

  var booted = false;
  var redirecting = false;
  var progressChain = Promise.resolve();
  var announceTimer = null;
  var jumpState = { tab: 'chapter', type: 'single' };
  var examHomeTimer = null;
  var examTakeTimer = null;
  var confirmCfg = { onOk: null, busy: false };

  /* ---------------- 基础工具 ---------------- */

  function appendChildren(node, children) {
    for (var i = 0; i < children.length; i++) {
      var child = children[i];
      if (child === null || child === undefined || child === false || child === true) continue;
      if (Array.isArray(child)) appendChildren(node, child);
      else if (child instanceof Node) node.appendChild(child);
      else node.appendChild(document.createTextNode(String(child)));
    }
  }

  function el(tag, attrs) {
    var node = document.createElement(tag);
    if (attrs) {
      var keys = Object.keys(attrs);
      for (var i = 0; i < keys.length; i++) {
        var key = keys[i];
        var value = attrs[key];
        if (value === undefined || value === null || value === false) continue;
        if (key === 'class') node.className = value;
        else if (key === 'text') node.textContent = value;
        else if (key === 'dataset') {
          var dk = Object.keys(value);
          for (var j = 0; j < dk.length; j++) node.dataset[dk[j]] = value[dk[j]];
        } else if (value === true) node.setAttribute(key, '');
        else node.setAttribute(key, String(value));
      }
    }
    appendChildren(node, Array.prototype.slice.call(arguments, 2));
    return node;
  }

  function btn(label, cls, opts) {
    opts = opts || {};
    var data = {};
    if (opts.dataset) {
      var keys = Object.keys(opts.dataset);
      for (var i = 0; i < keys.length; i++) data[keys[i]] = opts.dataset[keys[i]];
    }
    if (opts.action) data.action = opts.action;
    if (opts.path) data.path = opts.path;
    var attrs = { type: 'button', class: 'btn ' + cls, text: label };
    if (Object.keys(data).length) attrs.dataset = data;
    if (opts.disabled) attrs.disabled = true;
    if (opts.ariaLabel) attrs['aria-label'] = opts.ariaLabel;
    return el('button', attrs);
  }

  function makeProgress(max, value, cls, label) {
    var m = max > 0 ? max : 1;
    var v = Math.max(0, Math.min(value, m));
    return el('progress', {
      class: 'progress' + (cls ? ' ' + cls : ''),
      max: String(m),
      value: String(v),
      'aria-label': label || '进度'
    });
  }

  function sortKeys(list) {
    if (!Array.isArray(list)) return [];
    var seen = {};
    var out = [];
    for (var i = 0; i < list.length; i++) {
      var k = String(list[i]).toUpperCase();
      if (!seen[k]) { seen[k] = true; out.push(k); }
    }
    out.sort();
    return out;
  }

  function uuid() {
    try {
      if (window.crypto && typeof window.crypto.randomUUID === 'function') return window.crypto.randomUUID();
    } catch (e) { /* ignore */ }
    try {
      if (window.crypto && typeof window.crypto.getRandomValues === 'function') {
        var b = new Uint8Array(16);
        window.crypto.getRandomValues(b);
        b[6] = (b[6] & 0x0f) | 0x40;
        b[8] = (b[8] & 0x3f) | 0x80;
        var h = '';
        for (var i = 0; i < b.length; i++) h += b[i].toString(16).padStart(2, '0');
        return h.slice(0, 8) + '-' + h.slice(8, 12) + '-' + h.slice(12, 16) + '-' + h.slice(16, 20) + '-' + h.slice(20);
      }
    } catch (e2) { /* ignore */ }
    return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, function (c) {
      var r = Math.random() * 16 | 0;
      return (c === 'x' ? r : ((r & 3) | 8)).toString(16);
    });
  }

  function typeLabel(type) {
    return type === 'multi' ? '多选' : '单选';
  }

  function pad2(n) {
    return (n < 10 ? '0' : '') + n;
  }

  function formatClock(totalSec) {
    var s = Math.max(0, Math.floor(Number(totalSec) || 0));
    var h = Math.floor(s / 3600);
    var m = Math.floor((s % 3600) / 60);
    var sec = s % 60;
    if (h > 0) return h + ':' + pad2(m) + ':' + pad2(sec);
    return pad2(m) + ':' + pad2(sec);
  }

  function formatUsedTime(totalSec) {
    var s = Math.max(0, Math.floor(Number(totalSec) || 0));
    if (s < 60) return s + ' 秒';
    var h = Math.floor(s / 3600);
    var m = Math.floor((s % 3600) / 60);
    var sec = s % 60;
    if (h > 0) return h + ' 小时 ' + m + ' 分';
    if (sec === 0) return m + ' 分';
    return m + ' 分 ' + sec + ' 秒';
  }

  function formatDateTime(ts) {
    var n = Number(ts);
    if (!n) return '—';
    var d = new Date(n * 1000);
    if (isNaN(d.getTime())) return '—';
    return d.getFullYear() + '-' + pad2(d.getMonth() + 1) + '-' + pad2(d.getDate()) + ' ' + pad2(d.getHours()) + ':' + pad2(d.getMinutes());
  }

  function formatShortDateTime(ts) {
    var n = Number(ts);
    if (!n) return '—';
    var d = new Date(n * 1000);
    if (isNaN(d.getTime())) return '—';
    return pad2(d.getMonth() + 1) + '-' + pad2(d.getDate()) + ' ' + pad2(d.getHours()) + ':' + pad2(d.getMinutes());
  }

  function parseStrictInt(raw) {
    var s = String(raw === undefined || raw === null ? '' : raw).trim();
    if (!/^-?\d+$/.test(s)) return null;
    var n = Number(s);
    return Number.isSafeInteger(n) ? n : null;
  }

  function gradeInfo(score) {
    var s = Number(score);
    if (isNaN(s)) return { text: '—', cls: 'grade-fail' };
    if (s >= 90) return { text: '优秀', cls: 'grade-excellent' };
    if (s >= 80) return { text: '良好', cls: 'grade-good' };
    if (s >= 70) return { text: '中等', cls: 'grade-mid' };
    if (s >= 60) return { text: '及格', cls: 'grade-pass' };
    return { text: '不及格', cls: 'grade-fail' };
  }

  function examChapterStats() {
    var chapters = sortedChapters();
    var map = new Map();
    for (var i = 0; i < chapters.length; i++) {
      var ch = chapters[i];
      map.set(ch.code, {
        code: ch.code,
        title: ch.title,
        order: typeof ch.order === 'number' ? ch.order : i,
        total: 0,
        single: 0,
        multi: 0
      });
    }
    for (var j = 0; j < state.catalog.length; j++) {
      var it = state.catalog[j];
      if (it.active === false) continue;
      var entry = map.get(it.chapter_code);
      if (!entry) continue;
      entry.total += 1;
      if (it.type === 'multi') entry.multi += 1;
      else entry.single += 1;
    }
    var out = [];
    map.forEach(function (v) { out.push(v); });
    out.sort(function (a, b) { return a.order - b.order; });
    return out;
  }

  function chapterTitle(code) {
    if (state.boot && state.boot.bank && Array.isArray(state.boot.bank.chapters)) {
      var list = state.boot.bank.chapters;
      for (var i = 0; i < list.length; i++) {
        if (list[i].code === code) return list[i].title;
      }
    }
    return code || '';
  }

  function shortChapterTitle(title) {
    if (!title) return '';
    var s = String(title).trim();
    var idx = s.indexOf(' ');
    if (idx > 0) return s.slice(0, idx);
    var idx2 = s.indexOf('\u3000');
    if (idx2 > 0) return s.slice(0, idx2);
    return s;
  }

  function sortedChapters() {
    var list = (state.boot && state.boot.bank && Array.isArray(state.boot.bank.chapters)) ? state.boot.bank.chapters.slice() : [];
    list.sort(function (a, b) {
      var ao = typeof a.order === 'number' ? a.order : 0;
      var bo = typeof b.order === 'number' ? b.order : 0;
      return ao - bo;
    });
    return list;
  }

  function getTotal() {
    if (state.boot && state.boot.bank && typeof state.boot.bank.total === 'number') return state.boot.bank.total;
    return state.catalog.length || 764;
  }

  function countAnswered() {
    var n = 0;
    for (var i = 0; i < state.catalog.length; i++) {
      if (state.catalog[i].attempts > 0) n++;
    }
    return n;
  }

  function announce(text) {
    var live = document.getElementById('live');
    if (!live) return;
    live.textContent = '';
    if (announceTimer) clearTimeout(announceTimer);
    announceTimer = setTimeout(function () {
      live.textContent = text;
      announceTimer = null;
    }, 40);
  }

  /* ---------------- 网络与 401 ---------------- */

  function storedBank() {
    try {
      var raw = window.localStorage.getItem(BANK_STORAGE_KEY);
      return raw ? String(raw) : null;
    } catch (e) { return null; }
  }

  function rememberBank(code) {
    try { window.localStorage.setItem(BANK_STORAGE_KEY, String(code)); } catch (e) { /* ignore */ }
  }

  function withBank(path) {
    var code = state.bank || storedBank();
    if (!code) return path;
    var sep = path.indexOf('?') === -1 ? '?' : '&';
    return path + sep + 'bank=' + encodeURIComponent(code);
  }

  function api(path, opts) {
    opts = opts || {};
    var init = {
      method: opts.method || 'GET',
      credentials: 'same-origin',
      headers: { 'Accept': 'application/json' }
    };
    if (opts.body !== undefined) {
      var payload = opts.body;
      if (payload && typeof payload === 'object' && !Array.isArray(payload) && state.bank) {
        payload = Object.assign({}, payload, { bank: state.bank });
      }
      init.headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(payload);
    }
    return fetch(withBank(path), init).then(function (res) {
      return res.json().catch(function () { return null; }).then(function (data) {
        if (res.status === 401) {
          var err = new Error('unauthorized');
          err.unauthorized = true;
          err.status = 401;
          err.data = data;
          throw err;
        }
        if (!res.ok) {
          var message = (data && data.error && data.error.message) ? data.error.message : ('HTTP ' + res.status);
          var e = new Error(message);
          e.status = res.status;
          e.code = (data && data.error) ? data.error.code : null;
          e.data = data;
          throw e;
        }
        return data;
      });
    }, function () {
      var ne = new Error('network');
      ne.network = true;
      throw ne;
    });
  }

  function currentPendingPayload() {
    var payload = { savedAt: Date.now(), path: state.route || '/' };
    var q = state.q;
    if ((state.route === '/' || state.route === '/wrong/redo') && q && q.qid) {
      payload.qid = q.qid;
      payload.locked = !!(q.phase === 'ready' && q.locked);
      if (q.phase === 'ready' && !q.locked) payload.selected = Array.from(q.selected);
      if (state.route === '/wrong/redo' && state.redo) {
        payload.redo = {
          roundId: state.redo.roundId,
          scope: state.redo.scope,
          limit: state.redo.limit,
          ids: state.redo.ids.slice(),
          items: state.redo.items,
          idx: state.redo.idx,
          marks: state.redo.marks || {},
          totalActive: state.redo.totalActive,
          eligibleCount: state.redo.eligibleCount,
          selectedCount: state.redo.selectedCount
        };
      }
    }
    if (state.route === '/exam/take' && state.examTake) {
      var et = state.examTake;
      var dirtyList = [];
      if (et.exam && et.dirty) {
        et.dirty.forEach(function (entry, qid) {
          dirtyList.push({ qid: qid, selected: entry.selected.slice() });
        });
      }
      payload.exam = {
        examId: et.exam ? et.exam.id : null,
        idx: et.idx,
        dirty: dirtyList
      };
    }
    return payload;
  }

  function handleUnauthorized() {
    if (redirecting) return;
    redirecting = true;
    try {
      sessionStorage.setItem(PENDING_KEY, JSON.stringify(currentPendingPayload()));
    } catch (e) { /* ignore */ }
    var nextPath = (window.location.pathname === '/login') ? '/' : (window.location.pathname || '/');
    window.location.href = '/login?next=' + encodeURIComponent(nextPath) + '&expired=1';
  }

  function takePending(expectedPath) {
    try {
      var raw = sessionStorage.getItem(PENDING_KEY);
      if (!raw) return null;
      var obj = JSON.parse(raw);
      if (!obj || obj.path !== expectedPath) return null;
      if (typeof obj.savedAt === 'number' && Date.now() - obj.savedAt > 30 * 60 * 1000) {
        sessionStorage.removeItem(PENDING_KEY);
        return null;
      }
      sessionStorage.removeItem(PENDING_KEY);
      return obj;
    } catch (e) {
      return null;
    }
  }

  function saveProgress(qid, mode) {
    progressChain = progressChain.catch(function () { return null; }).then(function () {
      return api('/api/progress', { method: 'PUT', body: { qid: qid, mode: mode } }).then(function (res) {
        if (state.boot && res) {
          state.boot.progress = {
            last_qid: res.last_qid,
            last_mode: res.last_mode,
            updated_at: res.updated_at
          };
        }
        return res;
      }, function (err) {
        if (err && err.unauthorized) handleUnauthorized();
        return null;
      });
    });
    return progressChain;
  }

  /* ---------------- 启动 ---------------- */

  function canonicalPath(pathname) {
    var raw = String(pathname || '/').replace(/\/+$/, '') || '/';
    if (ROUTES.indexOf(raw) !== -1) return raw;
    if (EXAM_RESULT_RE.test(raw)) return raw;
    return null;
  }

  function resolveInitialRoute() {
    var canonical = canonicalPath(window.location.pathname);
    if (!canonical) {
      history.replaceState({}, '', '/');
      return '/';
    }
    if (canonical !== window.location.pathname) history.replaceState({}, '', canonical);
    return canonical;
  }

  function bootApp() {
    booted = false;
    var header = document.getElementById('topbar');
    if (header) { header.hidden = true; header.replaceChildren(); }
    hideBottombar();
    var view = document.getElementById('view');
    view.replaceChildren(buildLoadingBox('正在加载题库…'));

    api('/api/banks').then(function (res) {
      var list = (res && Array.isArray(res.items)) ? res.items : [];
      var fallback = (res && res.default) ? res.default : 'sizheng';
      var available = list.filter(function (b) { return b && b.available !== false && b.code; });
      state.banks = available;
      var wanted = storedBank();
      var known = available.some(function (b) { return b.code === wanted; });
      state.bank = known ? wanted : fallback;
      rememberBank(state.bank);
      return Promise.all([api('/api/bootstrap'), api('/api/catalog')]);
    }).then(function (results) {
      var boot = results[0];
      var cat = results[1];
      var items = (cat && Array.isArray(cat.items)) ? cat.items.slice() : [];
      items.sort(function (a, b) { return a.global_order - b.global_order; });
      state.boot = boot || {};
      if (state.boot.bank && state.boot.bank.code) {
        state.bank = state.boot.bank.code;
        rememberBank(state.bank);
      }
      state.catalog = items;
      state.byId = new Map();
      for (var i = 0; i < items.length; i++) state.byId.set(items[i].id, items[i]);
      state.orderedIds = [];
      state.orderIndex = new Map();
      for (var j = 0; j < items.length; j++) {
        if (items[j].active !== false) {
          state.orderIndex.set(items[j].id, state.orderedIds.length);
          state.orderedIds.push(items[j].id);
        }
      }
      state.wrongCount = (state.boot && typeof state.boot.wrong_count === 'number')
        ? state.boot.wrong_count
        : items.filter(function (it) { return it.in_wrong_book; }).length;
      state.wrongCounts = (state.boot && state.boot.wrong_counts) ? state.boot.wrong_counts : null;
      state.answerTotal = (state.boot && typeof state.boot.attempt_total === 'number') ? state.boot.attempt_total : 0;
      state.firstTipVisible = !(state.boot.progress && state.boot.progress.last_qid);
      booted = true;
      handleRouteChange(state.route);
    }).catch(function (err) {
      if (err && err.unauthorized) { handleUnauthorized(); return; }
      var header2 = document.getElementById('topbar');
      if (header2) { header2.hidden = true; header2.replaceChildren(); }
      hideBottombar();
      view.replaceChildren(buildErrorBox('题库加载失败，请检查服务', 'retry-boot'));
    });
  }

  function switchBank(code) {
    if (!code || code === state.bank) return;
    var ok = state.banks.some(function (b) { return b.code === code; });
    if (!ok) return;
    stopExamTimers();
    state.bank = code;
    rememberBank(code);
    state.q = null;
    state.redo = null;
    state.redoPhase = 'loading';
    state.redoTargetQid = null;
    state.redoPrefetch = null;
    state.redoSummary = false;
    state.redoSummaryCounts = null;
    state.summary = false;
    state.wrongState = { phase: 'idle' };
    state.wrongBook = { phase: 'idle', data: null, refreshing: false, error: null, busy: {}, actionError: null, startingRedo: false, startError: null };
    state.examForm = null;
    state.examHome = {
      phase: 'idle',
      active: null,
      deadlineLocal: 0,
      finalizedId: null,
      history: [],
      historyLoaded: false,
      activeError: null,
      historyError: null,
      notice: null,
      submitting: false
    };
    state.examTake = null;
    state.examResult = { phase: 'idle', id: null, exam: null, filter: null };
    state.examFlash = null;
    try { sessionStorage.removeItem(PENDING_KEY); } catch (e) { /* ignore */ }
    if (state.route === '/exam/take' || (state.route && EXAM_RESULT_RE.test(state.route))) {
      history.replaceState({}, '', '/');
      state.route = '/';
    }
    bootApp();
  }

  function bankTitle() {
    if (state.boot && state.boot.bank && state.boot.bank.title) return state.boot.bank.title;
    for (var i = 0; i < state.banks.length; i++) {
      if (state.banks[i].code === state.bank) return state.banks[i].title;
    }
    return '思想道德与法治';
  }

  function buildBankSwitch() {
    if (state.banks.length < 2) return null;
    var sel = el('select', {
      class: 'top-btn bank-select',
      id: 'bank-switch',
      'aria-label': '切换题库'
    });
    for (var i = 0; i < state.banks.length; i++) {
      var b = state.banks[i];
      var opt = el('option', { value: b.code, text: b.title });
      if (b.code === state.bank) opt.selected = true;
      sel.append(opt);
    }
    sel.addEventListener('change', function () { switchBank(sel.value); });
    return sel;
  }

  /* ---------------- 状态盒 ---------------- */

  function buildLoadingBox(text) {
    return el('div', { class: 'state-box', role: 'status' },
      el('span', { class: 'spinner', 'aria-hidden': 'true' }),
      el('p', { class: 'state-text', text: text })
    );
  }

  function buildErrorBox(message, retryAction) {
    return el('div', { class: 'state-box', role: 'alert' },
      el('div', { class: 'state-icon', 'aria-hidden': 'true', text: '!' }),
      el('p', { class: 'state-title', text: message }),
      btn('重试', 'btn-primary', { action: retryAction })
    );
  }

  /* ---------------- 顶栏 ---------------- */

  function ctxForQuestion(q) {
    if (!q) return { text: '加载中…', pos: 0 };
    if (q.phase === 'ready' && q.question) {
      return {
        text: shortChapterTitle(q.question.chapter.title) + ' · ' + typeLabel(q.question.type),
        pos: q.question.global_order + 1
      };
    }
    if (q.qid && state.byId.has(q.qid)) {
      var it = state.byId.get(q.qid);
      return {
        text: shortChapterTitle(chapterTitle(it.chapter_code)) + ' · ' + typeLabel(it.type),
        pos: it.global_order + 1
      };
    }
    return { text: '加载中…', pos: 0 };
  }

  function wrongBadge() {
    return el('span', {
      class: 'count-badge' + (state.wrongCount > 0 ? ' has-items' : ''),
      'data-wrong-count': '',
      text: String(state.wrongCount)
    });
  }

  function topLink(path, label, extra) {
    var attrs = { class: 'top-btn', href: path, 'data-link': path };
    return el('a', attrs, label, extra || null);
  }

  function buildTopbarSequential() {
    var header = document.getElementById('topbar');
    header.hidden = false;
    var total = getTotal();
    var ctx = ctxForQuestion(state.q);
    var row1 = el('div', { class: 'topbar-row topbar-row-main' },
      el('h1', { class: 'topbar-title', text: bankTitle() }),
      el('div', { class: 'topbar-actions' },
        buildBankSwitch(),
        topLink('/exam', '模考'),
        topLink('/wrong', '错题本', wrongBadge()),
        el('button', { type: 'button', class: 'top-btn', 'data-action': 'logout', text: '退出' })
      )
    );
    var row2 = el('div', { class: 'topbar-row topbar-row-context' },
      el('span', { class: 'ctx-label', text: ctx.text }),
      makeProgress(total, ctx.pos, '', '题目位置 ' + ctx.pos + '/' + total),
      el('span', { class: 'ctx-count', text: '已答 ' + countAnswered() + '/' + total }),
      el('button', { type: 'button', class: 'btn btn-ghost btn-jump', 'data-action': 'open-jump', text: '跳题' })
    );
    header.replaceChildren(el('div', { class: 'topbar-inner' }, row1, row2));
  }

  function buildTopbarRedo() {
    var header = document.getElementById('topbar');
    header.hidden = false;
    var total = getTotal();
    var r = state.redo;
    var phase = state.redoPhase;
    var n = r ? r.ids.length : 0;
    var posText;
    if (state.redoSummary) posText = '完成';
    else if (phase === 'loading') posText = '…';
    else if (phase === 'empty') posText = '0/0';
    else if (phase === 'error') posText = '—';
    else posText = r ? ((r.idx + 1) + '/' + n) : '0/0';

    var ctxText = '加载中…';
    var pos = 0;
    if (phase === 'empty') ctxText = '暂无待重刷错题';
    else if (phase === 'error') ctxText = '加载失败';
    else {
      var ctx = ctxForQuestion(state.q);
      ctxText = ctx.text;
      pos = ctx.pos;
    }
    var masteredCount = 0;
    if (r && r.marks) {
      for (var i = 0; i < r.ids.length; i++) {
        var mk = r.marks[r.ids[i]];
        if (mk && mk.autoMastered) masteredCount++;
      }
    }
    var row1 = el('div', { class: 'topbar-row topbar-row-main' },
      el('h1', { class: 'topbar-title topbar-title-redo' }, '智能重刷 ', el('span', { class: 'redo-pos', text: posText })),
      el('div', { class: 'topbar-actions' },
        topLink('/wrong', '返回错题本', wrongBadge()),
        el('button', { type: 'button', class: 'top-btn', 'data-action': 'logout', text: '退出' })
      )
    );
    var row2 = el('div', { class: 'topbar-row topbar-row-context' },
      el('span', { class: 'ctx-label', text: ctxText }),
      makeProgress(total, pos, '', '题目位置 ' + pos + '/' + total),
      el('span', { class: 'ctx-count', text: '本轮 ' + n + ' 题' }),
      el('span', { class: 'ctx-removed', text: masteredCount > 0 ? ('本轮已掌握 ' + masteredCount + ' 题') : '' })
    );
    header.replaceChildren(el('div', { class: 'topbar-inner' }, row1, row2));
  }

  function buildTopbarWrong() {
    var header = document.getElementById('topbar');
    header.hidden = false;
    var ws = state.wrongBook;
    var counts = state.wrongCounts || (ws.data && ws.data.counts) || null;
    var summaryText;
    if (ws.phase === 'loading' || ws.phase === 'idle') summaryText = '正在加载错题本…';
    else if (ws.phase === 'error') summaryText = '加载失败';
    else {
      var activeN = counts && typeof counts.active === 'number' ? counts.active : state.wrongCount;
      var masteredN = counts && typeof counts.mastered === 'number' ? counts.mastered : 0;
      summaryText = '待重刷 ' + activeN + ' 题 · 已掌握 ' + masteredN + ' 题' + (ws.refreshing ? ' · 刷新中…' : '');
    }

    var row1 = el('div', { class: 'topbar-row topbar-row-main' },
      el('h1', { class: 'topbar-title', text: '错题本' }),
      el('div', { class: 'topbar-actions' },
        buildBankSwitch(),
        topLink('/', '刷题'),
        topLink('/exam', '模考'),
        el('button', { type: 'button', class: 'top-btn', 'data-action': 'logout', text: '退出' })
      )
    );
    var row2 = el('div', { class: 'topbar-row topbar-row-context' },
      el('span', { class: 'ctx-label', text: summaryText })
    );
    header.replaceChildren(el('div', { class: 'topbar-inner' }, row1, row2));
  }

  function buildTopbarExamHome() {
    var header = document.getElementById('topbar');
    header.hidden = false;
    var eh = state.examHome;
    var summaryText;
    if (eh.phase === 'loading' || eh.phase === 'idle') summaryText = '正在加载模考信息…';
    else if (eh.phase === 'error') summaryText = '加载失败';
    else if (eh.active) summaryText = '进行中的模考：' + eh.active.title;
    else summaryText = '自组卷模考 · 交卷后查看成绩与逐题回顾';
    var row1 = el('div', { class: 'topbar-row topbar-row-main' },
      el('h1', { class: 'topbar-title', text: '模考' }),
      el('div', { class: 'topbar-actions' },
        buildBankSwitch(),
        topLink('/', '刷题'),
        topLink('/wrong', '错题本', wrongBadge()),
        el('button', { type: 'button', class: 'top-btn', 'data-action': 'logout', text: '退出' })
      )
    );
    var row2 = el('div', { class: 'topbar-row topbar-row-context' },
      el('span', { class: 'ctx-label', text: summaryText })
    );
    header.replaceChildren(el('div', { class: 'topbar-inner' }, row1, row2));
  }

  function buildTopbarExamTake() {
    var header = document.getElementById('topbar');
    header.hidden = false;
    var et = state.examTake;
    var exam = et && et.exam ? et.exam : null;
    var total = exam ? exam.questions.length : 0;
    var idx = et ? et.idx : 0;
    var answered = et ? countExamAnswered(exam) : 0;
    var panelOpen = !!(et && et.panelOpen);
    var timerText = '剩余 --:--';
    if (exam && et && et.deadlineLocal) {
      timerText = '剩余 ' + formatClock(Math.ceil((et.deadlineLocal - Date.now()) / 1000));
    }
    var row1 = el('div', { class: 'topbar-row topbar-row-main' },
      el('h1', { class: 'topbar-title', text: '模考作答' }),
      el('div', { class: 'topbar-actions' },
        el('button', {
          type: 'button',
          class: 'top-btn' + (panelOpen ? ' is-active' : ''),
          'data-action': 'exam-panel-toggle',
          'aria-expanded': panelOpen ? 'true' : 'false',
          text: '题号'
        }),
        el('button', { type: 'button', class: 'top-btn', 'data-action': 'exam-leave', text: '暂离' }),
        el('button', { type: 'button', class: 'top-btn', 'data-action': 'logout', text: '退出' })
      )
    );
    var row2 = el('div', { class: 'topbar-row topbar-row-context exam-topbar-context' },
      el('span', { class: 'ctx-count exam-ctx-answered', id: 'exam-answered-text', text: '已答 ' + answered + '/' + total }),
      el('span', { class: 'ctx-count exam-ctx-pos', id: 'exam-pos-text', text: total ? ('第 ' + (idx + 1) + '/' + total + ' 题') : '第 — 题' }),
      el('progress', {
        class: 'progress',
        id: 'exam-progress',
        max: String(total > 0 ? total : 1),
        value: String(Math.max(0, Math.min(answered, total > 0 ? total : 1))),
        'aria-label': '作答进度 ' + answered + '/' + total
      }),
      el('span', {
        class: 'exam-timer',
        id: 'exam-timer',
        role: 'timer',
        'aria-label': '考试剩余时间',
        text: timerText
      })
    );
    header.replaceChildren(el('div', { class: 'topbar-inner' }, row1, row2));
  }

  function buildTopbarExamResult() {
    var header = document.getElementById('topbar');
    header.hidden = false;
    var er = state.examResult;
    var exam = er && er.exam ? er.exam : null;
    var summaryText = '正在加载成绩…';
    if (er.phase === 'notfound') summaryText = '未找到该场模考';
    else if (er.phase === 'error') summaryText = '成绩加载失败';
    else if (exam) {
      summaryText = (exam.title || '模考') + (exam.score_display !== null && exam.score_display !== undefined ? (' · ' + exam.score_display + ' 分') : '');
    }
    var row1 = el('div', { class: 'topbar-row topbar-row-main' },
      el('h1', { class: 'topbar-title', text: '模考成绩' }),
      el('div', { class: 'topbar-actions' },
        topLink('/exam', '模考'),
        topLink('/wrong', '错题本', wrongBadge()),
        el('button', { type: 'button', class: 'top-btn', 'data-action': 'logout', text: '退出' })
      )
    );
    var row2 = el('div', { class: 'topbar-row topbar-row-context' },
      el('span', { class: 'ctx-label', text: summaryText })
    );
    header.replaceChildren(el('div', { class: 'topbar-inner' }, row1, row2));
  }

  /* ---------------- 底栏 ---------------- */

  function hideBottombar() {
    var bar = document.getElementById('bottombar');
    if (!bar) return;
    bar.hidden = true;
    bar.replaceChildren();
  }

  function renderBottombar() {
    var bar = document.getElementById('bottombar');
    if (!bar) return;
    if (state.route === '/exam/take') {
      renderExamBottombar(bar);
      return;
    }
    var q = state.q;
    var onQuestionRoute = (state.route === '/' || state.route === '/wrong/redo');
    if (!onQuestionRoute || state.summary || state.redoSummary || !q || q.phase !== 'ready') {
      bar.hidden = true;
      bar.replaceChildren();
      return;
    }
    var submitting = !!q.submitting;
    var locked = !!q.locked;
    var inner = el('div', { class: 'bottombar-inner' });

    if (state.route === '/wrong/redo') {
      var r = state.redo;
      if (!r) { bar.hidden = true; bar.replaceChildren(); return; }
      var rFirst = r.idx === 0;
      var rLast = r.idx === r.ids.length - 1;
      var prevBtn = btn('上一错题', 'btn-secondary', { action: 'redo-prev', disabled: rFirst || submitting });
      if (locked) {
        inner.append(
          prevBtn,
          btn('再做一次', 'btn-secondary', { action: 'again', disabled: submitting }),
          btn(rLast ? '完成' : '下一错题', 'btn-primary', { action: rLast ? 'finish-redo' : 'redo-next', disabled: submitting })
        );
      } else {
        inner.append(
          prevBtn,
          btn('下一错题', 'btn-secondary', { action: 'redo-next', disabled: rLast || submitting }),
          btn(submitting ? '提交中…' : '提交', 'btn-primary', { action: 'submit', disabled: submitting || q.selected.size === 0 })
        );
      }
    } else {
      var idx = state.orderIndex.has(q.qid) ? state.orderIndex.get(q.qid) : -1;
      var isFirst = idx <= 0;
      var isLast = idx >= state.orderedIds.length - 1;
      var prevB = btn('上一题', 'btn-secondary', { action: 'prev', disabled: isFirst || submitting });
      if (locked) {
        inner.append(
          prevB,
          btn('再做一次', 'btn-secondary', { action: 'again', disabled: submitting }),
          btn(isLast ? '完成' : '下一题', 'btn-primary', { action: isLast ? 'finish-seq' : 'next', disabled: submitting })
        );
      } else {
        inner.append(
          prevB,
          btn('下一题', 'btn-secondary', { action: 'next', disabled: isLast || submitting }),
          btn(submitting ? '提交中…' : '提交', 'btn-primary', { action: 'submit', disabled: submitting || q.selected.size === 0 })
        );
      }
    }
    bar.hidden = false;
    bar.replaceChildren(inner);
  }

  function renderExamBottombar(bar) {
    var et = state.examTake;
    if (!et || et.phase !== 'ready' || et.autoSubmitting || et.submitting || et.switching) {
      bar.hidden = true;
      bar.replaceChildren();
      return;
    }
    var n = et.exam.questions.length;
    var inner = el('div', { class: 'bottombar-inner' },
      btn('上一题', 'btn-secondary', { action: 'exam-prev', disabled: et.idx <= 0 }),
      btn('下一题', 'btn-secondary', { action: 'exam-next', disabled: et.idx >= n - 1 }),
      btn('交卷', 'btn-primary', { action: 'exam-submit-open' })
    );
    bar.hidden = false;
    bar.replaceChildren(inner);
  }

  /* ---------------- 题目与反馈 ---------------- */

  function optionDisplayState(key) {
    var q = state.q;
    if (!q.locked || !q.result) {
      var sel = q.selected.has(key);
      return {
        cls: sel ? 'is-selected' : '',
        mark: sel ? (q.question.type === 'multi' ? '✓' : '●') : '',
        picked: sel,
        verdict: ''
      };
    }
    var correct = q.result.answer_keys.indexOf(key) !== -1;
    var picked = q.result.selected.indexOf(key) !== -1;
    if (correct && picked) return { cls: 'is-correct', mark: '✓ 正确答案', picked: true, verdict: '正确答案' };
    if (correct) return { cls: 'is-correct', mark: '✓ 正确答案', picked: false, verdict: '正确答案' };
    if (picked) return { cls: 'is-wrong', mark: '✗ 你的选择', picked: true, verdict: '你的选择，错误' };
    return { cls: 'is-muted', mark: '', picked: false, verdict: '' };
  }

  function buildQuestionCard() {
    var q = state.q;
    var question = q.question;
    var multi = question.type === 'multi';
    var isRedo = state.route === '/wrong/redo';
    var removedMark = isRedo && state.redo && state.redo.marks && state.redo.marks[q.qid] && state.redo.marks[q.qid].removed;

    var side = [];
    side.push(el('span', {
      class: 'qattempts' + (q.stats.attempts > 0 ? '' : ' is-zero'),
      text: q.stats.attempts > 0 ? ('已作答 ' + q.stats.attempts + ' 次') : '未作答'
    }));
    if (q.inWrong) side.push(el('span', { class: 'badge badge-wrong', text: '错题' }));
    else if (removedMark) side.push(el('span', { class: 'badge badge-removed', text: '已移出' }));

    var card = el('article', { class: 'qcard', 'aria-labelledby': 'stem-text' });
    card.append(el('div', { class: 'qhead' },
      el('div', { class: 'qhead-main' },
        el('span', { class: 'badge badge-type badge-' + question.type, text: typeLabel(question.type) }),
        el('span', { class: 'qtitle', text: shortChapterTitle(question.chapter.title) + ' 第 ' + question.number + ' 题' }),
        el('span', { class: 'qorder', text: '顺位 ' + (question.global_order + 1) + '/' + getTotal() })
      ),
      el('div', { class: 'qhead-side' }, side)
    ));

    card.append(el('h2', { class: 'stem', id: 'stem-text', tabindex: '-1', text: question.stem }));

    if (multi) {
      var shownCount = (q.locked && q.result) ? q.result.selected.length : q.selected.size;
      card.append(el('p', { class: 'multi-hint' },
        '已选 ',
        el('strong', { id: 'multi-count', text: String(shownCount) }),
        ' 项'
      ));
    }

    var optsWrap = el('div', { class: 'options', role: 'group', 'aria-label': '选项' });
    var options = question.options || [];
    for (var i = 0; i < options.length; i++) {
      var o = options[i];
      var st = optionDisplayState(o.key);
      var selectedNow = q.locked ? (q.result && q.result.selected.indexOf(o.key) !== -1) : q.selected.has(o.key);
      var optionBtn = el('button', {
        type: 'button',
        class: 'option option-' + (multi ? 'multi' : 'single') + (st.cls ? ' ' + st.cls : ''),
        'data-opt': o.key,
        'aria-pressed': selectedNow ? 'true' : 'false',
        disabled: q.locked || q.submitting
      });
      optionBtn.append(
        el('span', { class: 'opt-key', 'aria-hidden': 'true', text: o.key }),
        el('span', { class: 'opt-text', text: o.text }),
        el('span', { class: 'opt-mark', text: st.mark })
      );
      var label = o.key + '. ' + o.text;
      if (q.locked) {
        if (st.verdict) label += '，' + st.verdict;
        if (st.picked) label += '，你选择了此项';
      } else {
        label += selectedNow ? '，已选' : '，未选';
      }
      optionBtn.setAttribute('aria-label', label);
      optsWrap.append(optionBtn);
    }
    card.append(optsWrap);
    return card;
  }

  function buildFeedback(result) {
    var correct = !!result.is_correct;
    var your = (result.selected && result.selected.length) ? sortKeys(result.selected).join('') : '—';
    var ans = sortKeys(result.answer_keys || []).join('');
    var head = el('div', { class: 'feedback-head' },
      el('span', { class: 'feedback-title', text: correct ? '✓ 回答正确' : '✗ 回答错误' })
    );
    if (result.change) head.append(el('span', { class: 'feedback-change', text: '· ' + result.change }));
    var box = el('div', {
      class: 'feedback ' + (correct ? 'is-correct' : 'is-wrong'),
      role: 'group',
      'aria-label': '作答结果'
    });
    box.append(head);
    box.append(el('div', { class: 'feedback-line' },
      '你的答案 ', el('strong', { text: your }),
      ' ／ 正确答案 ', el('strong', { text: ans })
    ));
    if (result.detail) box.append(el('div', { class: 'feedback-detail', text: result.detail }));
    return box;
  }

  function buildTip() {
    return el('div', { class: 'tip', role: 'note' },
      el('span', { class: 'tip-text', text: '从绪论第 1 题开始 · 答错进入练习错题；答对不再移出错题本，可到错题本“智能重刷”，连续答对 3 次自动掌握' }),
      el('button', {
        type: 'button',
        class: 'tip-close',
        'data-action': 'dismiss-tip',
        'aria-label': '关闭提示',
        text: '×'
      })
    );
  }

  function buildQuestionBlock() {
    var q = state.q;
    var frag = document.createDocumentFragment();
    if (state.route === '/' && state.firstTipVisible) frag.append(buildTip());
    if (state.route === '/wrong/redo') frag.append(buildRedoQuestionCard());
    else frag.append(buildQuestionCard());
    if (q.error) {
      frag.append(el('div', { class: 'inline-error', role: 'alert' },
        el('span', { 'aria-hidden': 'true', text: '!' }),
        el('span', { text: q.error })
      ));
    }
    if (state.route === '/wrong/redo') {
      if (q.locked && q.reviewResult) frag.append(buildRedoFeedback(q.reviewResult, q));
    } else if (q.locked && q.result) {
      frag.append(buildFeedback(q.result));
    }
    return frag;
  }

  /* ---------------- 小结与空态 ---------------- */

  function buildSeqSummary() {
    var answered = countAnswered();
    var total = getTotal();
    return el('section', { class: 'summary-card', 'aria-labelledby': 'summary-title' },
      el('div', { class: 'summary-icon summary-icon-ok', 'aria-hidden': 'true', text: '✓' }),
      el('h2', { class: 'summary-title', id: 'summary-title', tabindex: '-1', text: '顺序刷题完成' }),
      el('p', { class: 'summary-main', text: '已答 ' + answered + '/' + total + ' · 待重刷错题 ' + state.wrongCount + ' 题' }),
      el('p', { class: 'summary-sub', text: '答错会自动收进练习错题；顺序答对不再移出错题本，请到错题本“智能重刷”，连续答对 3 次即可自动掌握。' }),
      el('div', { class: 'summary-actions' },
        btn('查看错题本', 'btn-primary', { action: 'goto', path: '/wrong' }),
        btn('回到第 1 题', 'btn-secondary', { action: 'go-first' })
      )
    );
  }

  function redoSummaryStats() {
    var r = state.redo;
    var n = r ? r.ids.length : 0;
    var answered = 0;
    var correct = 0;
    var autoMastered = 0;
    if (r && r.marks) {
      for (var i = 0; i < r.ids.length; i++) {
        var mk = r.marks[r.ids[i]];
        if (!mk || !mk.answered) continue;
        answered++;
        if (mk.result && mk.result.is_correct) correct++;
        if (mk.autoMastered) autoMastered++;
      }
    }
    return { total: n, answered: answered, correct: correct, autoMastered: autoMastered };
  }

  function redoSummaryCounts() {
    var c = state.redoSummaryCounts;
    if (c && typeof c.active === 'number') {
      return { remaining: c.active, mastered: (typeof c.mastered === 'number' ? c.mastered : null) };
    }
    var mastered = (state.wrongCounts && typeof state.wrongCounts.mastered === 'number') ? state.wrongCounts.mastered : null;
    return { remaining: state.wrongCount, mastered: mastered };
  }

  function redoSummaryText() {
    var s = redoSummaryStats();
    var c = redoSummaryCounts();
    return '本轮共 ' + s.total + ' 题：答对 ' + s.correct + ' 题，自动掌握 ' + s.autoMastered + ' 题；剩余待重刷 ' +
      c.remaining + ' 题' + (c.mastered !== null ? ('，已掌握 ' + c.mastered + ' 题') : '');
  }

  function buildRedoSummary() {
    var s = redoSummaryStats();
    var missed = Math.max(0, s.total - s.answered);
    var sub = '连续答对 3 次即自动掌握并移入已掌握分类；答错则连对清零，之后更容易被抽到。';
    if (missed > 0) sub = '本轮还有 ' + missed + ' 题未作答，下次重刷会继续按遗忘风险抽取。' + sub;
    return el('section', { class: 'summary-card', 'aria-labelledby': 'summary-title' },
      el('div', { class: 'summary-icon summary-icon-ok', 'aria-hidden': 'true', text: '✓' }),
      el('h2', { class: 'summary-title', id: 'summary-title', tabindex: '-1', text: '本轮完成' }),
      el('p', { class: 'summary-main', text: redoSummaryText() }),
      el('p', { class: 'summary-sub', text: sub }),
      el('div', { class: 'summary-actions' },
        btn('返回错题本', 'btn-primary', { action: 'goto', path: '/wrong' }),
        btn('再来一轮', 'btn-secondary', { action: 'redo-restart' })
      )
    );
  }

  function buildRedoEmpty() {
    var scope = state.redo ? state.redo.scope : state.wrongScope;
    var scopeText = scope === 'exam' ? '考试错题' : (scope === 'practice' ? '练习错题' : '待重刷');
    return el('section', { class: 'empty-card', 'aria-labelledby': 'empty-title' },
      el('div', { class: 'empty-icon', 'aria-hidden': 'true', text: '✓' }),
      el('h2', { class: 'empty-title', id: 'empty-title', text: '暂无可重刷的错题' }),
      el('p', { class: 'empty-sub', text: '“' + scopeText + '”范围内没有未掌握的错题。可以切换重刷范围，或先去刷题、模考。' }),
      el('div', { class: 'summary-actions' },
        btn('返回错题本', 'btn-primary', { action: 'goto', path: '/wrong' }),
        btn('查看已掌握', 'btn-secondary', { action: 'goto-mastered' }),
        btn('去顺序刷题', 'btn-secondary', { action: 'goto', path: '/' })
      )
    );
  }

  /* ---------------- 视图渲染 ---------------- */

  function renderSequentialView() {
    if (!booted) return;
    buildTopbarSequential();
    var view = document.getElementById('view');
    if (state.summary) {
      view.replaceChildren(buildSeqSummary());
      renderBottombar();
      return;
    }
    var q = state.q;
    if (!q || q.phase === 'loading') {
      view.replaceChildren(buildLoadingBox('正在加载题目…'));
      renderBottombar();
      return;
    }
    if (q.phase === 'error') {
      view.replaceChildren(buildErrorBox('题库加载失败，请检查服务', 'retry-question'));
      renderBottombar();
      return;
    }
    view.replaceChildren(buildQuestionBlock());
    renderBottombar();
  }

  function renderRedoView() {
    if (!booted) return;
    buildTopbarRedo();
    var view = document.getElementById('view');
    if (state.redoSummary) {
      view.replaceChildren(buildRedoSummary());
      renderBottombar();
      return;
    }
    if (state.redoPhase === 'loading') {
      view.replaceChildren(buildLoadingBox('正在加载错题…'));
      renderBottombar();
      return;
    }
    if (state.redoPhase === 'error') {
      view.replaceChildren(buildErrorBox('题库加载失败，请检查服务', 'retry-redo'));
      renderBottombar();
      return;
    }
    if (state.redoPhase === 'empty') {
      view.replaceChildren(buildRedoEmpty());
      renderBottombar();
      return;
    }
    var q = state.q;
    if (!q || q.phase === 'loading') {
      view.replaceChildren(buildLoadingBox('正在加载题目…'));
      renderBottombar();
      return;
    }
    if (q.phase === 'error') {
      view.replaceChildren(buildErrorBox('题库加载失败，请检查服务', 'retry-question'));
      renderBottombar();
      return;
    }
    view.replaceChildren(buildQuestionBlock());
    renderBottombar();
  }

  function renderWrongView() {
    if (!booted) return;
    buildTopbarWrong();
    var view = document.getElementById('view');
    hideBottombar();
    var ws = state.wrongBook;
    if (ws.phase === 'loading' || ws.phase === 'idle') {
      view.replaceChildren(buildLoadingBox('正在加载错题本…'));
      return;
    }
    if (ws.phase === 'error') {
      view.replaceChildren(buildErrorBox('错题本加载失败，请检查服务', 'retry-wrong'));
      return;
    }
    view.replaceChildren(buildWrongBookContent());
  }

  function renderCurrentView() {
    if (!booted) return;
    if (state.route === '/') renderSequentialView();
    else if (state.route === '/wrong') renderWrongView();
    else if (state.route === '/wrong/redo') renderRedoView();
    else if (state.route === '/exam') renderExamHomeView();
    else if (state.route === '/exam/take') renderExamTakeView();
    else if (EXAM_RESULT_RE.test(state.route || '')) renderExamResultView();
  }

  /* ---------------- 错题本 2.0 数据与渲染 ---------------- */

  function normalizeWrongItem(it) {
    if (!it || typeof it !== 'object') return null;
    var stats = it.stats && typeof it.stats === 'object' ? it.stats : {};
    var attempts = (typeof it.attempts === 'number') ? it.attempts : (typeof stats.attempts === 'number' ? stats.attempts : 0);
    var required = (typeof it.required_streak === 'number' && it.required_streak > 0) ? it.required_streak : REQUIRED_STREAK;
    var out = {};
    var keys = Object.keys(it);
    for (var i = 0; i < keys.length; i++) out[keys[i]] = it[keys[i]];
    out.id = it.id;
    out.type = it.type === 'multi' ? 'multi' : 'single';
    out.selected = sortKeys(Array.isArray(it.selected) ? it.selected : []);
    out.answer_keys = sortKeys(Array.isArray(it.answer_keys) ? it.answer_keys : []);
    out.attempts = attempts;
    out.wrong_count = typeof it.wrong_count === 'number' ? it.wrong_count : 0;
    out.correct_streak = typeof it.correct_streak === 'number' ? it.correct_streak : 0;
    out.required_streak = required;
    out.error_prone = !!it.error_prone;
    out.forgetting = !!it.forgetting;
    out.in_exam_wrong = !!it.in_exam_wrong;
    out.in_practice_wrong = !!it.in_practice_wrong;
    out.chapter_title = it.chapter_title || chapterTitle(it.chapter_code);
    out.stem = typeof it.stem === 'string' ? it.stem : '';
    return out;
  }

  function normalizeWrongBookData(data) {
    data = data || {};
    var items = [];
    if (Array.isArray(data.items)) {
      for (var i = 0; i < data.items.length; i++) {
        var n = normalizeWrongItem(data.items[i]);
        if (n && n.id) items.push(n);
      }
    }
    var cats = (data.categories && typeof data.categories === 'object') ? data.categories : {};
    function catList(name, fallback) {
      var raw = Array.isArray(cats[name]) ? cats[name] : fallback;
      var out = [];
      for (var j = 0; j < raw.length; j++) {
        var it = normalizeWrongItem(raw[j]);
        if (it && it.id) out.push(it);
      }
      return out;
    }
    var exam = catList('exam', items.filter(function (it) { return it.in_exam_wrong; }));
    var practice = catList('practice', items.filter(function (it) { return it.in_practice_wrong; }));
    var mastered = catList('mastered', []);
    var counts = data.counts && typeof data.counts === 'object' ? data.counts : null;
    if (!counts) {
      var both = 0;
      for (var b = 0; b < items.length; b++) {
        if (items[b].in_exam_wrong && items[b].in_practice_wrong) both++;
      }
      counts = {
        exam: exam.length,
        practice: practice.length,
        mastered: mastered.length,
        active: items.length,
        all: items.length + mastered.length,
        both: both
      };
    }
    return {
      items: items,
      categories: { exam: exam, practice: practice, mastered: mastered },
      counts: counts,
      count: (typeof data.count === 'number') ? data.count : (typeof counts.active === 'number' ? counts.active : items.length)
    };
  }

  function fetchWrongBook() {
    return api('/api/wrong-book').then(normalizeWrongBookData);
  }

  function applyWrongCounts(counts) {
    if (!counts || typeof counts !== 'object') return;
    state.wrongCounts = counts;
    if (typeof counts.active === 'number') state.wrongCount = counts.active;
    else if (typeof counts.exam === 'number' && typeof counts.practice === 'number') {
      // 不同分类可能重叠，优先使用 active 字段；缺失时保守取 max
      state.wrongCount = Math.max(counts.exam, counts.practice);
    }
  }

  function buildTag(text, cls) {
    return el('span', { class: 'tag ' + cls, text: text });
  }

  function buildStreakEl(streak, required, mastered) {
    var req = required > 0 ? required : REQUIRED_STREAK;
    var cur = Math.max(0, Math.min(streak || 0, req));
    var dots = el('span', { class: 'streak-dots', 'aria-hidden': 'true' });
    for (var i = 0; i < req; i++) dots.append(el('span', { class: 'streak-dot' + (i < cur ? ' is-on' : '') }));
    var text = mastered ? '已掌握' : ('连对 ' + cur + '/' + req);
    return el('span', { class: 'wc-streak' + (mastered ? ' is-mastered' : ''), 'aria-label': text }, dots, el('span', { class: 'wc-streak-text', text: text }));
  }

  function buildWrongTags(it, includeMaster) {
    var wrap = el('div', { class: 'wc-tags' });
    if (includeMaster) wrap.append(buildTag('已掌握', 'tag-master'));
    if (it.error_prone) wrap.append(buildTag('易错', 'tag-error'));
    if (!includeMaster && it.forgetting) wrap.append(buildTag('可能遗忘', 'tag-forget'));
    if (it.in_exam_wrong) wrap.append(buildTag('考试', 'tag-exam'));
    if (it.in_practice_wrong) wrap.append(buildTag('练习', 'tag-practice'));
    return wrap;
  }

  function buildWrongEmpty() {
    return el('section', { class: 'empty-card', 'aria-labelledby': 'empty-title' },
      el('div', { class: 'empty-icon', 'aria-hidden': 'true', text: '✓' }),
      el('h2', { class: 'empty-title', id: 'empty-title', text: '还没有错题' }),
      el('p', { class: 'empty-sub', text: '考试或练习中答错的题会自动收进这里，之后可在本页智能重刷。' }),
      el('div', { class: 'summary-actions' },
        btn('去顺序刷题', 'btn-primary', { action: 'goto', path: '/' }),
        btn('去模考', 'btn-secondary', { action: 'goto', path: '/exam' })
      )
    );
  }

  function buildWrongCategoryEmpty(tab, counts) {
    var title = tab === 'exam' ? '暂无考试错题' : (tab === 'practice' ? '暂无练习错题' : '暂无已掌握错题');
    var sub = tab === 'exam'
      ? '模考中答错或未作答的题会出现在这里。'
      : (tab === 'practice' ? '顺序刷题或智能重刷中答错的题会出现在这里。' : '在智能重刷中连续答对 3 次会自动掌握，也可以手动标记已掌握。');
    var actions = [];
    if (counts.active > 0) {
      actions.push(btn('智能重刷', 'btn-primary', { action: 'start-smart-redo' }));
    }
    if (tab === 'exam' && counts.practice > 0) {
      actions.push(btn('查看练习错题', 'btn-secondary', { action: 'wrong-tab-goto', dataset: { tab: 'practice' } }));
    } else if (tab === 'practice' && counts.exam > 0) {
      actions.push(btn('查看考试错题', 'btn-secondary', { action: 'wrong-tab-goto', dataset: { tab: 'exam' } }));
    } else if (tab === 'mastered' && (counts.exam > 0 || counts.practice > 0)) {
      actions.push(btn('查看待重刷', 'btn-secondary', { action: 'wrong-tab-goto', dataset: { tab: counts.exam > 0 ? 'exam' : 'practice' } }));
    }
    if (!actions.length) actions.push(btn('去顺序刷题', 'btn-primary', { action: 'goto', path: '/' }));
    actions.push(btn('去模考', 'btn-secondary', { action: 'goto', path: '/exam' }));
    return el('section', { class: 'empty-card', 'aria-labelledby': 'empty-title' },
      el('div', { class: 'empty-icon', 'aria-hidden': 'true', text: '✓' }),
      el('h2', { class: 'empty-title', id: 'empty-title', text: title }),
      el('p', { class: 'empty-sub', text: sub }),
      el('div', { class: 'summary-actions' }, actions)
    );
  }

  function buildWrongTabs(counts) {
    var defs = [
      ['exam', '考试错题', counts.exam || 0],
      ['practice', '练习错题', counts.practice || 0],
      ['mastered', '已掌握', counts.mastered || 0]
    ];
    var seg = el('div', { class: 'seg wrong-tabs', role: 'tablist', 'aria-label': '错题分类' });
    for (var i = 0; i < defs.length; i++) {
      var code = defs[i][0];
      var active = state.wrongTab === code;
      seg.append(el('button', {
        type: 'button',
        class: 'seg-btn wrong-tab' + (active ? ' is-active' : ''),
        role: 'tab',
        'aria-selected': active ? 'true' : 'false',
        'data-action': 'wrong-tab',
        'data-tab': code
      },
        el('span', { class: 'wrong-tab-label', text: defs[i][1] }),
        el('span', { class: 'count-badge wrong-tab-count' + (defs[i][2] > 0 ? ' has-items' : ''), text: String(defs[i][2]) })
      ));
    }
    return seg;
  }

  function buildWrongToolbar(counts) {
    var scope = state.wrongScope;
    var eligible = scope === 'exam' ? (counts.exam || 0) : (scope === 'practice' ? (counts.practice || 0) : (counts.active || 0));
    var limit = state.wrongLimit;
    var picked = limit === 0 ? eligible : Math.min(limit, eligible);
    var starting = !!state.wrongBook.startingRedo;
    var card = el('section', { class: 'card wrong-toolbar', 'aria-label': '智能重刷设置' },
      el('div', { class: 'wrong-toolbar-head' },
        el('h2', { class: 'section-title', text: '智能重刷' }),
        el('span', { class: 'wrong-toolbar-eligible', text: '待重刷 ' + eligible + ' 题' })
      )
    );

    var scopeRow = el('div', { class: 'toolbar-row' },
      el('span', { class: 'toolbar-label', text: '重刷范围' })
    );
    var scopeSeg = el('div', { class: 'seg toolbar-seg', role: 'group', 'aria-label': '重刷范围' });
    for (var i = 0; i < REDO_SCOPE_OPTIONS.length; i++) {
      var sc = REDO_SCOPE_OPTIONS[i][0];
      var on = scope === sc;
      scopeSeg.append(el('button', {
        type: 'button',
        class: 'seg-btn' + (on ? ' is-active' : ''),
        'aria-pressed': on ? 'true' : 'false',
        'data-action': 'wrong-scope',
        'data-scope': sc,
        text: REDO_SCOPE_OPTIONS[i][1]
      }));
    }
    scopeRow.append(scopeSeg);
    card.append(scopeRow);

    var limitRow = el('div', { class: 'toolbar-row' },
      el('span', { class: 'toolbar-label', text: '本轮题数' })
    );
    var limitSeg = el('div', { class: 'seg toolbar-seg', role: 'group', 'aria-label': '本轮题数' });
    for (var j = 0; j < REDO_LIMIT_OPTIONS.length; j++) {
      var lv = REDO_LIMIT_OPTIONS[j];
      var lon = limit === lv;
      limitSeg.append(el('button', {
        type: 'button',
        class: 'seg-btn' + (lon ? ' is-active' : ''),
        'aria-pressed': lon ? 'true' : 'false',
        'data-action': 'wrong-limit',
        'data-limit': String(lv),
        text: lv === 0 ? '全部' : String(lv)
      }));
    }
    limitRow.append(limitSeg);
    card.append(limitRow);

    var hintText;
    if (eligible === 0) hintText = '该范围暂无待重刷错题，可切换重刷范围。';
    else if (limit === 0 || picked >= eligible) hintText = '本轮将重刷范围全部 ' + eligible + ' 题，易错、可能遗忘的题更靠前。';
    else hintText = '本轮从 ' + eligible + ' 题中按遗忘风险抽取 ' + picked + ' 题；易错、可能遗忘的题更容易入选且更靠前。';
    card.append(el('p', { class: 'toolbar-hint', text: hintText }));

    card.append(el('button', {
      type: 'button',
      class: 'btn btn-primary btn-block',
      'data-action': 'start-smart-redo',
      disabled: eligible === 0 || starting,
      text: starting ? '正在组队…' : '智能重刷'
    }));

    if (state.wrongBook.startError) {
      card.append(el('p', { class: 'form-error wrong-toolbar-error', role: 'alert', text: state.wrongBook.startError }));
    }
    return card;
  }

  function buildActiveWrongCard(it) {
    var busy = state.wrongBook.busy[it.id] || null;
    var chapter = shortChapterTitle(it.chapter_title || chapterTitle(it.chapter_code));
    var your = it.selected.length ? it.selected.join('') : '未作答';
    var ans = it.answer_keys.length ? it.answer_keys.join('') : '—';
    var card = el('article', { class: 'card wrong-card' },
      el('div', { class: 'wc-top' },
        el('div', { class: 'wc-meta' },
          el('span', { class: 'badge badge-type badge-' + it.type, text: typeLabel(it.type) }),
          el('span', { class: 'wi-num', text: chapter + ' · 原题号 ' + it.number })
        )
      ),
      buildWrongTags(it, false),
      el('p', { class: 'wc-stem', text: it.stem || '（题干暂不可用）' }),
      el('div', { class: 'wc-ans' },
        el('span', {}, '你的答案 ', el('strong', { text: your })),
        el('span', { class: 'wi-dot', 'aria-hidden': 'true', text: '·' }),
        el('span', {}, '正确答案 ', el('strong', { text: ans }))
      ),
      el('div', { class: 'wc-foot' },
        el('span', { class: 'wc-stat', text: '错误 ' + it.wrong_count + ' 次' }),
        el('span', { class: 'wc-stat', text: '已答 ' + it.attempts + ' 次' }),
        buildStreakEl(it.correct_streak, it.required_streak, false)
      ),
      el('div', { class: 'wc-actions' },
        btn(busy === 'redo' ? '正在加入…' : '重刷此题', 'btn-secondary', {
          action: 'wrong-redo-one',
          dataset: { qid: it.id },
          disabled: !!busy
        }),
        btn(busy === 'master' ? '处理中…' : '标记已掌握', 'btn-primary', {
          action: 'wrong-master',
          dataset: { qid: it.id },
          disabled: !!busy
        })
      )
    );
    return card;
  }

  function buildMasteredCard(it) {
    var busy = state.wrongBook.busy[it.id] || null;
    var chapter = shortChapterTitle(it.chapter_title || chapterTitle(it.chapter_code));
    var your = it.selected.length ? it.selected.join('') : '未作答';
    var ans = it.answer_keys.length ? it.answer_keys.join('') : '—';
    var byText = it.mastered_by === 'auto' ? '自动掌握' : '手动掌握';
    var when = formatDateTime(it.mastered_at);
    return el('article', { class: 'card wrong-card mastered-card' },
      el('div', { class: 'wc-top' },
        el('div', { class: 'wc-meta' },
          el('span', { class: 'badge badge-type badge-' + it.type, text: typeLabel(it.type) }),
          el('span', { class: 'wi-num', text: chapter + ' · 原题号 ' + it.number })
        )
      ),
      buildWrongTags(it, true),
      el('p', { class: 'wc-stem', text: it.stem || '（题干暂不可用）' }),
      el('div', { class: 'wc-ans' },
        el('span', {}, '你的答案 ', el('strong', { text: your })),
        el('span', { class: 'wi-dot', 'aria-hidden': 'true', text: '·' }),
        el('span', {}, '正确答案 ', el('strong', { text: ans }))
      ),
      el('div', { class: 'wc-foot' },
        el('span', { class: 'wc-stat', text: '错误 ' + it.wrong_count + ' 次' }),
        el('span', { class: 'wc-stat', text: '已答 ' + it.attempts + ' 次' }),
        el('span', { class: 'wc-by', text: byText + ' · ' + when })
      ),
      el('div', { class: 'wc-actions wc-actions-single' },
        btn(busy === 'unmaster' ? '处理中…' : '移回重练', 'btn-secondary', {
          action: 'wrong-unmaster',
          dataset: { qid: it.id },
          disabled: !!busy
        })
      )
    );
  }

  function buildWrongBookContent() {
    var ws = state.wrongBook;
    var data = ws.data;
    var counts = data.counts || {};
    var frag = document.createDocumentFragment();

    if (ws.actionError) {
      frag.append(el('div', { class: 'notice notice-error', role: 'alert', text: ws.actionError }));
    }
    if (ws.refreshing) {
      frag.append(el('div', { class: 'inline-loading', role: 'status' },
        el('span', { class: 'spinner spinner-sm', 'aria-hidden': 'true' }),
        el('span', { text: '正在刷新错题数据…' })
      ));
    }
    if (!counts.active && !counts.mastered) {
      frag.append(buildWrongEmpty());
      return frag;
    }
    frag.append(buildWrongTabs(counts));
    frag.append(buildWrongToolbar(counts));
    var list = data.categories[state.wrongTab] || [];
    if (!list.length) {
      frag.append(buildWrongCategoryEmpty(state.wrongTab, counts));
      return frag;
    }
    var wrap = el('div', { class: 'wrong-cards', role: 'tabpanel', 'aria-label': state.wrongTab === 'mastered' ? '已掌握错题' : (state.wrongTab === 'exam' ? '考试错题' : '练习错题') });
    for (var i = 0; i < list.length; i++) {
      wrap.append(state.wrongTab === 'mastered' ? buildMasteredCard(list[i]) : buildActiveWrongCard(list[i]));
    }
    frag.append(wrap);
    return frag;
  }

  /* ---------------- 智能重刷题卡与反馈 ---------------- */

  function redoCurrentStreak(q) {
    var meta = q.reviewMeta || {};
    var ws = null;
    if (q.reviewResult && q.reviewResult.wrong_state) ws = q.reviewResult.wrong_state;
    else if (q.wrongState) ws = q.wrongState;
    var streak = typeof meta.correct_streak === 'number' ? meta.correct_streak : 0;
    var req = (typeof meta.required_streak === 'number' && meta.required_streak > 0) ? meta.required_streak : REQUIRED_STREAK;
    if (ws) {
      if (typeof ws.correct_streak === 'number') streak = ws.correct_streak;
      if (typeof ws.required_streak === 'number' && ws.required_streak > 0) req = ws.required_streak;
    }
    return { streak: streak, required: req, mastered: !!(ws && ws.status === 'mastered') };
  }

  function buildOptionButton(q, o, multi) {
    var st = optionDisplayState(o.key);
    var selectedNow = q.locked ? !!(q.result && q.result.selected.indexOf(o.key) !== -1) : q.selected.has(o.key);
    var optionBtn = el('button', {
      type: 'button',
      class: 'option option-' + (multi ? 'multi' : 'single') + (st.cls ? ' ' + st.cls : ''),
      'data-opt': o.key,
      'aria-pressed': selectedNow ? 'true' : 'false',
      disabled: q.locked || q.submitting
    },
      el('span', { class: 'opt-key', 'aria-hidden': 'true', text: o.key }),
      el('span', { class: 'opt-text', text: o.text }),
      el('span', { class: 'opt-mark', text: st.mark })
    );
    var label = o.key + '. ' + o.text;
    if (q.locked) {
      if (st.verdict) label += '，' + st.verdict;
      if (st.picked) label += '，你选择了此项';
    } else {
      label += selectedNow ? '，已选' : '，未选';
    }
    optionBtn.setAttribute('aria-label', label);
    return optionBtn;
  }

  function buildRedoQuestionCard() {
    var q = state.q;
    var question = q.question;
    var multi = question.type === 'multi';
    var r = state.redo;
    var n = r ? r.ids.length : 0;
    var idx = r ? r.idx : 0;
    var meta = q.reviewMeta || {};
    var ws = q.wrongState || null;
    var streakInfo = redoCurrentStreak(q);

    var tags = el('div', { class: 'redo-tags' });
    if (meta.error_prone) tags.append(buildTag('易错', 'tag-error'));
    if (meta.forgetting) tags.append(buildTag('可能遗忘', 'tag-forget'));
    if (ws && ws.in_exam_wrong) tags.append(buildTag('考试', 'tag-exam'));
    if (ws && ws.in_practice_wrong) tags.append(buildTag('练习', 'tag-practice'));
    // 若来源信息暂不可用，至少仍显示一个错题标签
    if (!ws || (!ws.in_exam_wrong && !ws.in_practice_wrong)) {
      if (!tags.childNodes.length) tags.append(buildTag('错题', 'tag-practice'));
    }

    var side = [];
    side.push(buildStreakEl(streakInfo.streak, streakInfo.required, streakInfo.mastered));

    var card = el('article', { class: 'qcard redo-qcard', 'aria-labelledby': 'stem-text' });
    card.append(el('div', { class: 'qhead' },
      el('div', { class: 'qhead-main' },
        el('span', { class: 'badge badge-type badge-' + question.type, text: typeLabel(question.type) }),
        el('span', { class: 'qtitle', text: shortChapterTitle(question.chapter.title) + ' 第 ' + question.number + ' 题' }),
        el('span', { class: 'qorder', text: '本轮 ' + (idx + 1) + '/' + n })
      ),
      el('div', { class: 'qhead-side' }, side)
    ));
    if (tags.childNodes.length) card.append(tags);
    if (q.repeatRound && !q.locked) {
      card.append(el('p', { class: 'redo-repeat-hint', text: '本题本轮已作答过：再做一次只重新判分，不计连对次数' }));
    }
    card.append(el('h2', { class: 'stem', id: 'stem-text', tabindex: '-1', text: question.stem }));
    if (multi) {
      var shownCount = (q.locked && q.result) ? q.result.selected.length : q.selected.size;
      card.append(el('p', { class: 'multi-hint' },
        '已选 ',
        el('strong', { id: 'multi-count', text: String(shownCount) }),
        ' 项'
      ));
    }
    var optsWrap = el('div', { class: 'options', role: 'group', 'aria-label': '选项' });
    var options = question.options || [];
    for (var i = 0; i < options.length; i++) optsWrap.append(buildOptionButton(q, options[i], multi));
    card.append(optsWrap);
    return card;
  }

  function buildRedoFeedback(rr, q) {
    var correct = !!rr.is_correct;
    var ws = rr.wrong_state || null;
    var your = rr.selected.length ? sortKeys(rr.selected).join('') : '未作答';
    var ans = sortKeys(rr.answer_keys || []).join('');
    var required = (ws && typeof ws.required_streak === 'number' && ws.required_streak > 0) ? ws.required_streak : REQUIRED_STREAK;
    var streak = (ws && typeof ws.correct_streak === 'number') ? ws.correct_streak : 0;
    var autoNow = !!(rr.auto_mastered_now || (ws && ws.auto_mastered_now));
    var mastered = !!(ws && ws.status === 'mastered');
    var counted = !!(ws && ws.streak_counted);

    var head = el('div', { class: 'feedback-head' },
      el('span', { class: 'feedback-title', text: correct ? '✓ 回答正确' : '✗ 回答错误' })
    );
    var box = el('div', {
      class: 'feedback redo-feedback ' + (correct ? 'is-correct' : 'is-wrong'),
      role: 'group',
      'aria-label': '作答结果'
    });

    if (correct) {
      if (autoNow) {
        head.append(el('span', { class: 'feedback-change', text: '· 已自动掌握' }));
        box.append(head);
        box.append(el('div', { class: 'feedback-line' },
          '你的答案 ', el('strong', { text: your }),
          ' ／ 正确答案 ', el('strong', { text: ans })
        ));
        box.append(el('div', { class: 'mastered-banner', text: '已掌握，移入已掌握分类，不再进入重刷' }));
        box.append(el('div', { class: 'feedback-line feedback-detail', text: '已连续答对 ' + required + ' 次，本题已自动掌握。' }));
      } else if (mastered) {
        head.append(el('span', { class: 'feedback-change', text: '· 已掌握' }));
        box.append(head);
        box.append(el('div', { class: 'feedback-line' },
          '你的答案 ', el('strong', { text: your }),
          ' ／ 正确答案 ', el('strong', { text: ans })
        ));
        box.append(el('div', { class: 'feedback-line feedback-detail', text: '本题已掌握，不再进入智能重刷。' }));
      } else if (counted) {
        var remain = Math.max(0, required - streak);
        head.append(el('span', { class: 'feedback-change', text: '· 连对 ' + streak + '/' + required }));
        box.append(head);
        box.append(el('div', { class: 'feedback-line' },
          '你的答案 ', el('strong', { text: your }),
          ' ／ 正确答案 ', el('strong', { text: ans })
        ));
        box.append(el('div', { class: 'feedback-line feedback-detail', text: remain > 0 ? ('连对进度 ' + streak + '/' + required + '，再连续答对 ' + remain + ' 次即可自动掌握。') : '已达成掌握条件。' }));
      } else {
        head.append(el('span', { class: 'feedback-change', text: '· 连对 ' + streak + '/' + required }));
        box.append(head);
        box.append(el('div', { class: 'feedback-line' },
          '你的答案 ', el('strong', { text: your }),
          ' ／ 正确答案 ', el('strong', { text: ans })
        ));
        box.append(el('div', { class: 'feedback-line feedback-detail', text: '本轮已作答过，本次不计连对（连对保持 ' + streak + '/' + required + '）。' }));
      }
      box.append(el('div', { class: 'redo-feedback-streak' }, buildStreakEl(streak, required, autoNow || mastered)));
    } else {
      head.append(el('span', { class: 'feedback-change', text: '· 连对清零' }));
      box.append(head);
      box.append(el('div', { class: 'feedback-line' },
        '你的答案 ', el('strong', { text: your }),
        ' ／ 正确答案 ', el('strong', { text: ans })
      ));
      box.append(el('div', { class: 'feedback-line' }, '连对清零：当前连对 ', el('strong', { text: '0/' + required })));
      box.append(el('div', { class: 'feedback-line feedback-detail', text: '答错后连对清零，之后更容易被抽到；连续答对 ' + required + ' 次可自动掌握。' }));
      if (ws && ws.round_first === false) {
        box.append(el('div', { class: 'feedback-line feedback-detail', text: '本轮已作答过，本次不计入错误次数。' }));
      }
      box.append(el('div', { class: 'redo-feedback-streak' }, buildStreakEl(0, required, false)));
    }
    return box;
  }

  /* ---------------- 路由与进入视图 ---------------- */

  function parseRoute() {
    var canonical = canonicalPath(window.location.pathname);
    return canonical || '/';
  }

  function routeTitle(path) {
    var name = bankTitle();
    if (EXAM_RESULT_RE.test(path || '')) return '模考成绩 · ' + name;
    if (path === '/wrong') return '错题本 · ' + name;
    if (path === '/wrong/redo') return '智能重刷 · ' + name;
    if (path === '/exam') return '模考 · ' + name;
    if (path === '/exam/take') return '模考作答 · ' + name;
    return name + ' · 刷题';
  }

  function stopExamTimers() {
    if (examHomeTimer) { clearInterval(examHomeTimer); examHomeTimer = null; }
    if (examTakeTimer) { clearInterval(examTakeTimer); examTakeTimer = null; }
  }

  function navigate(path, opts) {
    opts = opts || {};
    var p = canonicalPath(path) || '/';
    if (p === state.route) {
      window.scrollTo(0, 0);
      return;
    }
    if (opts.replace) history.replaceState({}, '', p);
    else history.pushState({}, '', p);
    handleRouteChange(p);
  }

  function handleRouteChange(path) {
    var prev = state.route;
    stopExamTimers();
    if (prev === '/wrong/redo' && path !== '/wrong/redo') {
      state.redo = null;
      state.redoPhase = 'loading';
      state.redoSummary = false;
      state.redoSummaryCounts = null;
    }
    if (prev === '/exam/take' && path !== '/exam/take' && state.examTake) {
      var leaving = state.examTake;
      state.examTake = null;
      // 离开作答页不放弃考试；未落库的修改在后台尽力保存
      if (leaving.flushOnLeave) {
        try { leaving.flushOnLeave(); } catch (e) { /* ignore */ }
      }
    }
    if (path !== '/wrong/redo') {
      state.redoSummary = false;
      state.redoSummaryCounts = null;
      state.redoPrefetch = null;
    }
    if (path !== '/') state.summary = false;
    state.route = path;
    document.title = routeTitle(path);
    window.scrollTo(0, 0);
    if (path === '/') enterSequential();
    else if (path === '/wrong') enterWrong();
    else if (path === '/wrong/redo') enterRedo();
    else if (path === '/exam') enterExamHome();
    else if (path === '/exam/take') enterExamTake();
    else if (EXAM_RESULT_RE.test(path)) enterExamResult(path);
  }

  function enterSequential() {
    state.summary = false;
    var ordered = state.orderedIds;
    if (!ordered.length) {
      var header = document.getElementById('topbar');
      if (header) { header.hidden = true; header.replaceChildren(); }
      hideBottombar();
      document.getElementById('view').replaceChildren(buildErrorBox('题库加载失败，请检查服务', 'retry-boot'));
      return;
    }
    var pending = takePending('/');
    var target = null;
    if (pending && pending.qid && state.byId.has(pending.qid)) target = pending.qid;
    if (!target) {
      var last = state.boot && state.boot.progress ? state.boot.progress.last_qid : null;
      target = (last && state.byId.has(last)) ? last : ordered[0];
    }
    var sameQid = !!(pending && pending.qid === target);
    var pendingUnlocked = !!(sameQid && pending.locked === false);
    var restoreSelection = (pendingUnlocked && Array.isArray(pending.selected)) ? pending.selected : null;
    startSequentialLoad(target, {
      saveProgress: sameQid,
      restoreSelection: restoreSelection,
      forceUnlocked: pendingUnlocked,
      fromNav: false,
      announceText: (pendingUnlocked && restoreSelection && restoreSelection.length) ? '已恢复未提交的选择' : ''
    });
  }

  function refreshWrongBookData(seq) {
    return fetchWrongBook().then(function (data) {
      if (seq !== state.navSeq) return null;
      state.wrongBook.data = data;
      state.wrongBook.phase = 'ready';
      state.wrongBook.refreshing = false;
      applyWrongCounts(data.counts);
      if (state.route === '/wrong') renderWrongView();
      return data;
    }).catch(function (err) {
      if (seq !== state.navSeq) return null;
      if (err && err.unauthorized) { handleUnauthorized(); return null; }
      state.wrongBook.refreshing = false;
      if (!state.wrongBook.data) {
        state.wrongBook.phase = 'error';
      } else {
        state.wrongBook.actionError = '错题数据刷新失败，当前显示的可能不是最新内容';
      }
      if (state.route === '/wrong') renderWrongView();
      return null;
    });
  }

  function enterWrong() {
    var seq = ++state.navSeq;
    state.q = null;
    state.summary = false;
    state.wrongBook.actionError = null;
    state.wrongBook.startError = null;
    state.wrongBook.startingRedo = false;
    state.wrongBook.busy = {};
    if (!state.wrongBook.data) {
      state.wrongBook.phase = 'loading';
    } else {
      state.wrongBook.phase = 'ready';
      state.wrongBook.refreshing = true;
    }
    renderWrongView();
    refreshWrongBookData(seq);
  }

  function reloadWrongBook() {
    var seq = state.navSeq;
    state.wrongBook.refreshing = true;
    state.wrongBook.actionError = null;
    if (state.route === '/wrong') renderWrongView();
    return refreshWrongBookData(seq);
  }

  function applyRedoRoundResp(resp, seq) {
    var queue = (resp && Array.isArray(resp.queue)) ? resp.queue.slice() : [];
    var itemsArr = (resp && Array.isArray(resp.items)) ? resp.items : [];
    var itemsMap = {};
    for (var i = 0; i < itemsArr.length; i++) {
      var meta = itemsArr[i];
      if (meta && meta.id) itemsMap[meta.id] = meta;
    }
    for (var k = 0; k < queue.length; k++) {
      var qid = queue[k];
      if (!itemsMap[qid]) {
        var cat = state.byId.get(qid);
        itemsMap[qid] = {
          id: qid,
          chapter_code: cat ? cat.chapter_code : '',
          section_order: cat ? cat.section_order : 0,
          number: cat ? cat.number : 0,
          type: cat ? cat.type : 'single',
          global_order: cat ? cat.global_order : 0,
          tags: [],
          correct_streak: 0,
          required_streak: REQUIRED_STREAK
        };
      }
    }
    if (!resp || !resp.round_id || !queue.length) {
      state.redo = {
        roundId: null,
        scope: (resp && resp.scope) || state.wrongScope,
        limit: (resp && typeof resp.limit === 'number') ? resp.limit : state.wrongLimit,
        ids: [],
        items: {},
        idx: 0,
        marks: {},
        totalActive: (resp && typeof resp.total_active === 'number') ? resp.total_active : 0,
        eligibleCount: (resp && typeof resp.eligible_count === 'number') ? resp.eligible_count : 0,
        selectedCount: 0
      };
      state.redoPhase = 'empty';
      renderRedoView();
      return;
    }
    state.redo = {
      roundId: resp.round_id,
      scope: resp.scope || state.wrongScope,
      limit: typeof resp.limit === 'number' ? resp.limit : state.wrongLimit,
      ids: queue,
      items: itemsMap,
      idx: 0,
      marks: {},
      totalActive: typeof resp.total_active === 'number' ? resp.total_active : 0,
      eligibleCount: typeof resp.eligible_count === 'number' ? resp.eligible_count : queue.length,
      selectedCount: typeof resp.selected_count === 'number' ? resp.selected_count : queue.length
    };
    state.redoPhase = 'ready';
    startRedoLoad(queue[0], { saveProgress: true, fromNav: false });
  }

  function enterRedo() {
    var seq = ++state.navSeq;
    state.redoSummary = false;
    state.redoSummaryCounts = null;
    state.redo = null;
    state.redoPhase = 'loading';
    state.q = null;
    renderRedoView();

    var pending = takePending('/wrong/redo');
    var snapshot = null;
    var restoreSelection = null;
    var restoreUnlocked = false;
    if (pending && pending.redo && Array.isArray(pending.redo.ids) && pending.redo.ids.length) {
      var pr = pending.redo;
      var ids = [];
      for (var i = 0; i < pr.ids.length; i++) {
        if (state.byId.has(pr.ids[i])) ids.push(pr.ids[i]);
      }
      if (ids.length) {
        var idx = 0;
        if (pending.qid && ids.indexOf(pending.qid) !== -1) idx = ids.indexOf(pending.qid);
        else if (typeof pr.idx === 'number') idx = Math.min(Math.max(pr.idx, 0), ids.length - 1);
        var items = {};
        if (pr.items && typeof pr.items === 'object') {
          Object.keys(pr.items).forEach(function (key) {
            if (pr.items[key]) items[key] = pr.items[key];
          });
        }
        for (var m = 0; m < ids.length; m++) {
          if (!items[ids[m]]) {
            var cat = state.byId.get(ids[m]);
            items[ids[m]] = {
              id: ids[m],
              chapter_code: cat ? cat.chapter_code : '',
              section_order: cat ? cat.section_order : 0,
              number: cat ? cat.number : 0,
              type: cat ? cat.type : 'single',
              global_order: cat ? cat.global_order : 0,
              tags: [],
              correct_streak: 0,
              required_streak: REQUIRED_STREAK
            };
          }
        }
        snapshot = {
          roundId: pr.roundId,
          scope: pr.scope || state.wrongScope,
          limit: typeof pr.limit === 'number' ? pr.limit : state.wrongLimit,
          ids: ids,
          items: items,
          idx: idx,
          marks: Object.assign({}, pr.marks || {}),
          totalActive: pr.totalActive || 0,
          eligibleCount: pr.eligibleCount || 0,
          selectedCount: pr.selectedCount || ids.length
        };
        if (pending.qid === ids[idx] && pending.locked === false) {
          restoreUnlocked = true;
          if (Array.isArray(pending.selected)) restoreSelection = pending.selected;
        }
      }
    }

    var targetQid = state.redoTargetQid;
    state.redoTargetQid = null;

    if (snapshot) {
      state.redo = snapshot;
      state.redoPhase = 'ready';
      startRedoLoad(snapshot.ids[snapshot.idx], {
        saveProgress: true,
        restoreSelection: restoreSelection,
        forceLocked: !!(pending && pending.locked && pending.qid === snapshot.ids[snapshot.idx]),
        forceUnlocked: restoreUnlocked,
        fromNav: false,
        announceText: restoreSelection && restoreSelection.length ? '已恢复未提交的选择' : ''
      });
      return;
    }

    var prefetched = state.redoPrefetch;
    state.redoPrefetch = null;
    var queuePromise;
    if (prefetched) {
      queuePromise = Promise.resolve(prefetched);
    } else {
      queuePromise = api('/api/wrong-book/redo-queue', {
        method: 'POST',
        body: { scope: state.wrongScope, limit: state.wrongLimit }
      });
    }
    queuePromise.then(function (resp) {
      if (seq !== state.navSeq) return;
      applyRedoRoundResp(resp, seq);
    }).catch(function (err) {
      if (seq !== state.navSeq) return;
      if (err && err.unauthorized) { handleUnauthorized(); return; }
      state.redoPhase = 'error';
      state.redoError = (err && err.message) ? err.message : '';
      renderRedoView();
    });
  }

  function startSequentialLoad(qid, opts) {
    opts = opts || {};
    state.summary = false;
    var seq = ++state.navSeq;
    state.q = { phase: 'loading', qid: qid };
    renderSequentialView();
    if (opts.fromNav) window.scrollTo(0, 0);
    loadQuestionInto(qid, 'sequential', seq, opts);
  }

  function startRedoLoad(qid, opts) {
    opts = opts || {};
    state.redoSummary = false;
    var seq = ++state.navSeq;
    state.q = { phase: 'loading', qid: qid, mode: 'review' };
    renderRedoView();
    if (opts.fromNav) window.scrollTo(0, 0);
    loadQuestionInto(qid, 'review', seq, opts);
  }

  function loadQuestionInto(qid, mode, seq, opts) {
    opts = opts || {};
    api('/api/questions/' + encodeURIComponent(qid)).then(function (data) {
      if (seq !== state.navSeq) return;
      if (!data || !data.question) throw new Error('bad payload');
      var d = data;
      var stats = d.stats || {};
      var la = d.last_attempt || null;
      var wrongState = stats.wrong_state || null;
      var inWrong = (typeof stats.in_wrong_book === 'boolean') ? stats.in_wrong_book : !!(la && !la.is_correct && (!wrongState || wrongState.status === 'active'));
      // 顺序刷题恢复上次结果；智能重刷仅在“本轮已作答”或断线恢复的已提交状态下锁定，
      // 首次进入某道错题时直接进入可作答状态（否则每题都需先点一次「再做一次」）。
      var answeredMark = (mode === 'review' && state.redo && state.redo.marks) ? (state.redo.marks[qid] || null) : null;
      var reviewMeta = (mode === 'review' && state.redo && state.redo.items) ? (state.redo.items[qid] || null) : null;
      var isLocked;
      if (opts.forceUnlocked === true) isLocked = false;
      else if (mode === 'review') isLocked = !!(answeredMark || (opts.forceLocked === true && la));
      else isLocked = !!la;
      var q = {
        phase: 'ready',
        qid: qid,
        question: d.question,
        stats: {
          attempts: typeof stats.attempts === 'number' ? stats.attempts : 0,
          correct_count: typeof stats.correct_count === 'number' ? stats.correct_count : 0,
          wrong_count: typeof stats.wrong_count === 'number' ? stats.wrong_count : 0,
          in_wrong_book: inWrong
        },
        last_attempt: la,
        wrongState: wrongState,
        reviewMeta: reviewMeta,
        repeatRound: !!answeredMark,
        reviewResult: null,
        locked: isLocked,
        result: null,
        inWrong: inWrong,
        selected: new Set(),
        submitting: false,
        error: null,
        pendingAttempt: null
      };
      if (isLocked) {
        if (mode === 'review') {
          if (answeredMark && answeredMark.result) {
            q.reviewResult = answeredMark.result;
            if (answeredMark.result.wrong_state) q.wrongState = answeredMark.result.wrong_state;
            q.result = {
              is_correct: !!answeredMark.result.is_correct,
              selected: sortKeys(answeredMark.result.selected || []),
              answer_keys: sortKeys(answeredMark.result.answer_keys || []),
              wrong_book: inWrong,
              change: ''
            };
          } else if (la) {
            var laSel = sortKeys(la.selected || []);
            var laAns = sortKeys(la.answer_keys || []);
            q.reviewResult = {
              is_correct: !!la.is_correct,
              selected: laSel,
              answer_keys: laAns,
              wrong_state: wrongState,
              auto_mastered_now: false,
              streak_counted: false,
              round_first: false
            };
            q.result = {
              is_correct: !!la.is_correct,
              selected: laSel,
              answer_keys: laAns,
              wrong_book: inWrong,
              change: ''
            };
          }
        } else if (la) {
          q.result = {
            is_correct: !!la.is_correct,
            selected: sortKeys(la.selected || []),
            answer_keys: sortKeys(la.answer_keys || []),
            wrong_book: inWrong,
            change: ''
          };
        }
      }
      if (!q.locked && Array.isArray(opts.restoreSelection)) {
        var valid = {};
        var options = q.question.options || [];
        for (var i = 0; i < options.length; i++) valid[options[i].key] = true;
        for (var j = 0; j < opts.restoreSelection.length; j++) {
          var k = String(opts.restoreSelection[j]).toUpperCase();
          if (valid[k]) q.selected.add(k);
        }
      }
      state.q = q;
      var cat = state.byId.get(qid);
      if (cat) {
        cat.attempts = q.stats.attempts;
        cat.in_wrong_book = q.inWrong;
        cat.last_correct = la ? !!la.is_correct : null;
      }
      if (opts.saveProgress) saveProgress(qid, mode);
      if (mode === 'review') renderRedoView();
      else renderSequentialView();
      if (opts.fromNav) {
        window.scrollTo(0, 0);
        var stem = document.getElementById('stem-text');
        if (stem) {
          try { stem.focus({ preventScroll: true }); } catch (e) { /* ignore */ }
        }
      }
      if (opts.announceText) announce(opts.announceText);
      else if (opts.fromNav) {
        announce(shortChapterTitle(q.question.chapter.title) + ' ' + typeLabel(q.question.type) + ' 第 ' + q.question.number + ' 题');
      }
    }).catch(function (err) {
      if (seq !== state.navSeq) return;
      if (err && err.unauthorized) { handleUnauthorized(); return; }
      if (err && err.status === 404 && mode === 'sequential' && !opts.triedFallback) {
        var first = state.orderedIds[0];
        if (first && first !== qid) {
          startSequentialLoad(first, {
            saveProgress: true,
            fromNav: opts.fromNav,
            triedFallback: true
          });
          return;
        }
      }
      state.q = { phase: 'error', qid: qid, mode: mode };
      if (mode === 'review') renderRedoView();
      else renderSequentialView();
    });
  }

  function retryQuestion() {
    var q = state.q;
    if (!q || !q.qid) return;
    if (state.route === '/wrong/redo') startRedoLoad(q.qid, { saveProgress: false, fromNav: false });
    else startSequentialLoad(q.qid, { saveProgress: false, fromNav: false });
  }

  /* ---------------- 作答交互 ---------------- */

  function syncSelectionUI() {
    var q = state.q;
    if (!q || q.phase !== 'ready' || q.locked) return;
    var card = document.querySelector('.qcard');
    if (!card) return;
    var multi = q.question.type === 'multi';
    var options = q.question.options || [];
    var optionMap = {};
    for (var i = 0; i < options.length; i++) optionMap[options[i].key] = options[i];
    var btns = card.querySelectorAll('[data-opt]');
    for (var b = 0; b < btns.length; b++) {
      var optionBtn = btns[b];
      var key = optionBtn.dataset.opt;
      var sel = q.selected.has(key);
      optionBtn.classList.toggle('is-selected', sel);
      optionBtn.setAttribute('aria-pressed', sel ? 'true' : 'false');
      var o = optionMap[key];
      optionBtn.setAttribute('aria-label', key + '. ' + (o ? o.text : '') + (sel ? '，已选' : '，未选'));
      var mark = optionBtn.querySelector('.opt-mark');
      if (mark) mark.textContent = sel ? (multi ? '✓' : '●') : '';
    }
    var countEl = document.getElementById('multi-count');
    if (countEl) countEl.textContent = String(q.selected.size);
    var submitBtn = document.querySelector('#bottombar [data-action="submit"]');
    if (submitBtn) submitBtn.disabled = !!q.submitting || q.selected.size === 0;
    if (!q.error) {
      var errBox = document.querySelector('.inline-error');
      if (errBox && errBox.parentNode) errBox.parentNode.removeChild(errBox);
    }
  }

  function toggleOption(key) {
    var q = state.q;
    if (!q || q.phase !== 'ready' || q.locked || q.submitting) return;
    if (state.summary || state.redoSummary) return;
    if (state.route !== '/' && state.route !== '/wrong/redo') return;
    var valid = false;
    var options = q.question.options || [];
    for (var i = 0; i < options.length; i++) {
      if (options[i].key === key) { valid = true; break; }
    }
    if (!valid) return;
    var before = sortKeys(Array.from(q.selected)).join(',');
    if (q.question.type === 'multi') {
      if (q.selected.has(key)) q.selected.delete(key);
      else q.selected.add(key);
    } else {
      q.selected.clear();
      q.selected.add(key);
    }
    var after = sortKeys(Array.from(q.selected)).join(',');
    if (before !== after) q.pendingAttempt = null;
    if (q.error) q.error = null;
    syncSelectionUI();
  }

  function submitCurrent() {
    var q = state.q;
    if (!q || q.phase !== 'ready' || q.locked || q.submitting) return;
    if (state.summary || state.redoSummary) return;
    if (state.route !== '/' && state.route !== '/wrong/redo') return;
    var selected = sortKeys(Array.from(q.selected));
    if (!selected.length) return;
    var mode = (state.route === '/wrong/redo') ? 'review' : 'sequential';
    var sig = selected.join(',');
    var attemptId;
    if (q.pendingAttempt && q.pendingAttempt.sig === sig) attemptId = q.pendingAttempt.id;
    else {
      attemptId = uuid();
      q.pendingAttempt = { id: attemptId, sig: sig };
    }
    var mySeq = state.navSeq;
    var body = { qid: q.qid, mode: mode, selected: selected, attempt_id: attemptId };
    if (mode === 'review' && state.redo && state.redo.roundId) body.round_id = state.redo.roundId;
    q.submitting = true;
    q.error = null;
    renderCurrentView();

    api('/api/answers', {
      method: 'POST',
      body: body
    }).then(function (resp) {
      if (state.q !== q || mySeq !== state.navSeq) return;
      q.submitting = false;
      q.pendingAttempt = null;
      q.locked = true;
      var correct = !!(resp && resp.is_correct);
      var sel = sortKeys(resp && resp.selected ? resp.selected : selected);
      var ans = sortKeys(resp && resp.answer_keys ? resp.answer_keys : []);
      var ws = (resp && resp.wrong_state && typeof resp.wrong_state === 'object') ? resp.wrong_state : null;
      var nowInWrong = (resp && typeof resp.wrong_book === 'boolean') ? resp.wrong_book : !!(ws ? ws.status === 'active' : !correct);
      var announceMsg;

      if (mode === 'review') {
        var rr = {
          is_correct: correct,
          selected: sel,
          answer_keys: ans,
          wrong_state: ws,
          auto_mastered_now: !!(ws && ws.auto_mastered_now) || !!(resp && resp.auto_mastered_now),
          streak_counted: !!(ws && ws.streak_counted),
          round_first: ws ? ws.round_first !== false : true,
          idempotent: !!(resp && resp.idempotent)
        };
        var prevActive = q.wrongState ? (q.wrongState.status === 'active') : true;
        var newActive = ws ? (ws.status === 'active') : nowInWrong;
        q.reviewResult = rr;
        if (ws) q.wrongState = ws;
        q.result = {
          is_correct: correct,
          selected: sel,
          answer_keys: ans,
          wrong_book: nowInWrong,
          change: ''
        };
        q.inWrong = nowInWrong;
        state.wrongCount = Math.max(0, state.wrongCount + (newActive ? 1 : 0) - (prevActive ? 1 : 0));
        if (state.wrongCounts) {
          state.wrongCounts.active = state.wrongCount;
          if (newActive && !prevActive && typeof state.wrongCounts.mastered === 'number') {
            state.wrongCounts.mastered = Math.max(0, state.wrongCounts.mastered - 1);
          } else if (!newActive && prevActive) {
            if (typeof state.wrongCounts.mastered === 'number') state.wrongCounts.mastered += 1;
            else state.wrongCounts.mastered = 1;
          }
        }
        if (state.redo) {
          if (!state.redo.marks) state.redo.marks = {};
          state.redo.marks[q.qid] = {
            answered: true,
            result: rr,
            autoMastered: rr.auto_mastered_now,
            correct: correct
          };
          if (state.redo.items && state.redo.items[q.qid] && ws) {
            if (typeof ws.correct_streak === 'number') state.redo.items[q.qid].correct_streak = ws.correct_streak;
            if (typeof ws.required_streak === 'number' && ws.required_streak > 0) state.redo.items[q.qid].required_streak = ws.required_streak;
          }
        }
        if (correct) {
          if (rr.auto_mastered_now) {
            announceMsg = '回答正确。已掌握，移入已掌握分类，不再进入重刷';
          } else if (ws && ws.status === 'mastered') {
            announceMsg = '回答正确。本题已掌握';
          } else if (rr.streak_counted) {
            announceMsg = '回答正确。连对 ' + ((ws && ws.correct_streak) || 0) + '/' + ((ws && ws.required_streak) || REQUIRED_STREAK);
          } else {
            announceMsg = '回答正确。本轮已作答过，本次不计连对';
          }
        } else {
          announceMsg = '回答错误。连对清零，之后更容易被抽到。正确答案 ' + ans.join('');
        }
      } else {
        var prevInWrong = !!q.inWrong;
        if (ws) q.wrongState = ws;
        var change = '';
        var detail = '';
        if (correct) {
          if (nowInWrong) {
            change = '仍在错题本 · 去智能重刷连续答对 3 次可掌握';
            detail = '顺序答对不再移出错题本；请到错题本“智能重刷”，连续答对 3 次即可自动掌握。';
          }
        } else {
          change = prevInWrong ? '仍在练习错题' : '已加入练习错题';
          detail = '答错会进入练习错题；在错题本“智能重刷”中连续答对 3 次即可自动掌握。';
        }
        q.result = {
          is_correct: correct,
          selected: sel,
          answer_keys: ans,
          wrong_book: nowInWrong,
          change: change,
          detail: detail
        };
        q.inWrong = nowInWrong;
        state.wrongCount = Math.max(0, state.wrongCount + (nowInWrong ? 1 : 0) - (prevInWrong ? 1 : 0));
        if (state.wrongCounts) {
          if (nowInWrong && !prevInWrong) {
            state.wrongCounts.active = state.wrongCount;
            if (typeof state.wrongCounts.practice === 'number') state.wrongCounts.practice += 1;
          } else if (!nowInWrong && prevInWrong) {
            state.wrongCounts.active = state.wrongCount;
          }
        }
        announceMsg = (correct ? '回答正确' : '回答错误') +
          '。你的答案 ' + (sel.length ? sel.join('') : '无') +
          '，正确答案 ' + ans.join('') +
          (change ? '。' + change : '');
      }

      q.stats.attempts = (resp && typeof resp.attempts === 'number') ? resp.attempts : (q.stats.attempts + 1);
      q.stats.in_wrong_book = nowInWrong;
      if (resp && typeof resp.correct_count === 'number') q.stats.correct_count = resp.correct_count;
      else if (correct) q.stats.correct_count += 1;
      if (resp && typeof resp.wrong_count === 'number') q.stats.wrong_count = resp.wrong_count;
      else if (!correct) q.stats.wrong_count += 1;

      var cat = state.byId.get(q.qid);
      if (cat) {
        cat.attempts = q.stats.attempts;
        cat.in_wrong_book = nowInWrong;
        cat.last_correct = correct;
      }
      if (state.boot) state.boot.attempt_total = (state.boot.attempt_total || 0) + 1;
      state.firstTipVisible = false;
      saveProgress(q.qid, mode);
      renderCurrentView();
      announce(announceMsg);
      focusBottomPrimary();
    }).catch(function (err) {
      if (state.q !== q || mySeq !== state.navSeq) return;
      q.submitting = false;
      if (err && err.unauthorized) {
        handleUnauthorized();
        return;
      }
      q.error = '提交失败，答案未保存，请稍后重试';
      renderCurrentView();
      announce(q.error);
    });
  }

  function focusBottomPrimary() {
    var b = document.querySelector('#bottombar .btn-primary');
    if (b) {
      try { b.focus({ preventScroll: true }); } catch (e) { /* ignore */ }
    }
  }

  function againCurrent() {
    var q = state.q;
    if (!q || q.phase !== 'ready' || !q.locked || q.submitting) return;
    if ((state.route !== '/' && state.route !== '/wrong/redo') || state.summary || state.redoSummary) return;
    q.locked = false;
    q.result = null;
    q.selected = new Set();
    q.error = null;
    q.pendingAttempt = null;
    if (state.route === '/wrong/redo' && state.redo && state.redo.marks && state.redo.marks[q.qid]) {
      q.repeatRound = true;
    }
    renderCurrentView();
    var stem = document.getElementById('stem-text');
    if (stem) {
      try { stem.focus({ preventScroll: true }); } catch (e) { /* ignore */ }
    }
    announce('已清空选择，可重新作答');
  }

  function seqStep(delta) {
    var q = state.q;
    if (!q || q.phase !== 'ready' || q.submitting) return;
    if (state.route !== '/') return;
    if (!state.orderIndex.has(q.qid)) return;
    var nextIdx = state.orderIndex.get(q.qid) + delta;
    if (nextIdx < 0 || nextIdx >= state.orderedIds.length) return;
    startSequentialLoad(state.orderedIds[nextIdx], { saveProgress: true, fromNav: true });
  }

  function redoStep(delta) {
    var q = state.q;
    var r = state.redo;
    if (!q || q.phase !== 'ready' || q.submitting || !r) return;
    if (state.route !== '/wrong/redo') return;
    var nextIdx = r.idx + delta;
    if (nextIdx < 0 || nextIdx >= r.ids.length) return;
    r.idx = nextIdx;
    startRedoLoad(r.ids[nextIdx], { saveProgress: true, fromNav: true });
  }

  function finishSequential() {
    if (state.route !== '/') return;
    state.summary = true;
    renderSequentialView();
    window.scrollTo(0, 0);
    var headline = '顺序刷题完成。已答 ' + countAnswered() + '/' + getTotal() + '，错题 ' + state.wrongCount + ' 题';
    announce(headline);
    var h = document.getElementById('summary-title');
    if (h) { try { h.focus({ preventScroll: true }); } catch (e) { /* ignore */ } }
    refreshWrongCount();
  }

  function finishRedo() {
    if (state.route !== '/wrong/redo') return;
    state.redoSummary = true;
    state.redoSummaryCounts = null;
    renderRedoView();
    window.scrollTo(0, 0);
    announce('本轮完成。' + redoSummaryText());
    var h = document.getElementById('summary-title');
    if (h) { try { h.focus({ preventScroll: true }); } catch (e) { /* ignore */ } }
    refreshWrongCount();
  }

  function refreshWrongCount() {
    var seq = state.navSeq;
    api('/api/wrong-book').then(function (wb) {
      if (!wb) return;
      if (wb.counts && typeof wb.counts === 'object') applyWrongCounts(wb.counts);
      else if (typeof wb.count === 'number') state.wrongCount = wb.count;
      if (seq !== state.navSeq) return;
      if (state.summary) {
        renderCurrentView();
      } else if (state.redoSummary) {
        state.redoSummaryCounts = wb.counts || null;
        renderCurrentView();
      }
    }).catch(function (err) {
      if (err && err.unauthorized) handleUnauthorized();
    });
  }

  function goFirst() {
    if (!state.orderedIds.length) return;
    state.summary = false;
    startSequentialLoad(state.orderedIds[0], { saveProgress: true, fromNav: true });
  }

  function dismissTip() {
    state.firstTipVisible = false;
    var tip = document.querySelector('.tip');
    if (tip && tip.parentNode) tip.parentNode.removeChild(tip);
  }

  /* ---------------- 跳题面板 ---------------- */

  function openDialog(dlg) {
    if (!dlg) return;
    if (typeof dlg.showModal === 'function') {
      if (!dlg.open) dlg.showModal();
    } else {
      dlg.setAttribute('open', '');
    }
  }

  function closeDialog(dlg) {
    if (!dlg) return;
    if (typeof dlg.close === 'function') {
      if (dlg.open) dlg.close();
    } else {
      dlg.removeAttribute('open');
    }
  }

  function initJumpDialog() {
    var dlg = document.getElementById('jump-dialog');
    if (!dlg) return;
    var closeBtn = document.getElementById('jump-close-btn');
    var chapterEl = document.getElementById('jump-chapter');
    var numberEl = document.getElementById('jump-number');
    var hashEl = document.getElementById('jump-hash');
    var errChapter = document.getElementById('jump-error-chapter');
    var errHash = document.getElementById('jump-error-hash');
    var formChapter = document.getElementById('jump-panel-chapter');
    var formHash = document.getElementById('jump-panel-hash');
    var tabs = dlg.querySelectorAll('[data-jump-tab]');
    var typeBtns = dlg.querySelectorAll('[data-jump-type]');

    function setTab(tab) {
      jumpState.tab = tab === 'hash' ? 'hash' : 'chapter';
      for (var i = 0; i < tabs.length; i++) {
        var t = tabs[i];
        var active = t.dataset.jumpTab === jumpState.tab;
        t.classList.toggle('is-active', active);
        t.setAttribute('aria-selected', active ? 'true' : 'false');
      }
      formChapter.hidden = jumpState.tab !== 'chapter';
      formHash.hidden = jumpState.tab !== 'hash';
    }

    function setType(type) {
      jumpState.type = type === 'multi' ? 'multi' : 'single';
      for (var i = 0; i < typeBtns.length; i++) {
        var b = typeBtns[i];
        var active = b.dataset.jumpType === jumpState.type;
        b.classList.toggle('is-active', active);
        b.setAttribute('aria-pressed', active ? 'true' : 'false');
      }
    }

    if (closeBtn) closeBtn.addEventListener('click', function () { closeDialog(dlg); });

    for (var i = 0; i < tabs.length; i++) {
      tabs[i].addEventListener('click', function (ev) {
        var tab = ev.currentTarget.dataset.jumpTab;
        setTab(tab);
        if (tab === 'hash') { try { hashEl.focus(); } catch (e) { /* ignore */ } }
        else { try { numberEl.focus(); } catch (e2) { /* ignore */ } }
      });
    }
    for (var j = 0; j < typeBtns.length; j++) {
      typeBtns[j].addEventListener('click', function (ev) {
        setType(ev.currentTarget.dataset.jumpType);
        updateJumpHint();
        if (errChapter) errChapter.textContent = '';
      });
    }
    if (chapterEl) {
      chapterEl.addEventListener('change', function () {
        updateJumpHint();
        if (errChapter) errChapter.textContent = '';
      });
    }
    if (numberEl) {
      numberEl.addEventListener('input', function () {
        if (errChapter) errChapter.textContent = '';
      });
    }
    if (hashEl) {
      hashEl.addEventListener('input', function () {
        if (errHash) errHash.textContent = '';
      });
    }

    if (formChapter) {
      formChapter.addEventListener('submit', function (ev) {
        ev.preventDefault();
        if (errChapter) errChapter.textContent = '';
        var raw = (numberEl.value || '').trim();
        if (!raw) {
          if (errChapter) errChapter.textContent = '请输入题号';
          try { numberEl.focus(); } catch (e) { /* ignore */ }
          return;
        }
        var range = getJumpRange();
        if (range.count === 0) {
          if (errChapter) errChapter.textContent = '本章暂无' + range.label + '题';
          return;
        }
        var num = Number(raw);
        var validInt = /^\d+$/.test(raw) && Number.isInteger(num);
        if (!validInt || num < range.min || num > range.max) {
          if (errChapter) errChapter.textContent = '本章' + range.label + '共 ' + range.count + ' 题，请输入 ' + range.min + '–' + range.max;
          return;
        }
        var code = chapterEl.value;
        var sectionOrder = jumpState.type === 'multi' ? 1 : 0;
        var found = null;
        for (var k = 0; k < state.catalog.length; k++) {
          var it = state.catalog[k];
          if (it.active === false) continue;
          if (it.chapter_code === code && it.section_order === sectionOrder && it.number === num) {
            found = it;
            break;
          }
        }
        if (!found) {
          if (errChapter) errChapter.textContent = '本章' + range.label + '共 ' + range.count + ' 题，请输入 ' + range.min + '–' + range.max;
          return;
        }
        performJump(found.id);
      });
    }

    if (formHash) {
      formHash.addEventListener('submit', function (ev) {
        ev.preventDefault();
        if (errHash) errHash.textContent = '';
        var rawHash = (hashEl.value || '').trim().toLowerCase();
        if (!rawHash) {
          if (errHash) errHash.textContent = '请输入哈希';
          try { hashEl.focus(); } catch (e) { /* ignore */ }
          return;
        }
        var exact = null;
        for (var a = 0; a < state.catalog.length; a++) {
          var ca = state.catalog[a];
          if (ca.active === false) continue;
          if (ca.id.toLowerCase() === rawHash) { exact = ca; break; }
        }
        if (exact) { performJump(exact.id); return; }
        var matches = [];
        for (var b = 0; b < state.catalog.length; b++) {
          var cb = state.catalog[b];
          if (cb.active === false) continue;
          if (cb.id.toLowerCase().indexOf(rawHash) === 0) matches.push(cb);
        }
        if (matches.length === 1) {
          performJump(matches[0].id);
          return;
        }
        if (matches.length > 1) {
          if (errHash) errHash.textContent = '该前缀匹配多道题，请粘贴完整哈希';
          return;
        }
        if (errHash) errHash.textContent = '未找到对应题目，请检查哈希是否完整';
      });
    }

    dlg.addEventListener('click', function (ev) {
      if (ev.target !== dlg) return;
      var rect = dlg.getBoundingClientRect();
      if (ev.clientX < rect.left || ev.clientX > rect.right || ev.clientY < rect.top || ev.clientY > rect.bottom) {
        closeDialog(dlg);
      }
    });
  }

  function getJumpRange() {
    var chapterEl = document.getElementById('jump-chapter');
    var code = chapterEl ? chapterEl.value : '';
    var sectionOrder = jumpState.type === 'multi' ? 1 : 0;
    var nums = [];
    for (var i = 0; i < state.catalog.length; i++) {
      var it = state.catalog[i];
      if (it.active === false) continue;
      if (it.chapter_code === code && it.section_order === sectionOrder) nums.push(it.number);
    }
    var count = nums.length;
    var min = count ? Math.min.apply(null, nums) : 0;
    var max = count ? Math.max.apply(null, nums) : 0;
    return { count: count, min: min, max: max, label: jumpState.type === 'multi' ? '多选' : '单选' };
  }

  function updateJumpHint() {
    var hint = document.getElementById('jump-range-hint');
    if (!hint) return;
    var r = getJumpRange();
    if (r.count === 0) hint.textContent = '本章暂无' + r.label + '题';
    else hint.textContent = '本章' + r.label + '共 ' + r.count + ' 题（' + r.min + '–' + r.max + '）';
  }

  function populateJumpChapters() {
    var select = document.getElementById('jump-chapter');
    if (!select) return;
    var chapters = sortedChapters();
    var prev = select.value;
    select.replaceChildren();
    for (var i = 0; i < chapters.length; i++) {
      select.append(el('option', { value: chapters[i].code, text: chapters[i].title }));
    }
    if (prev && chapters.some(function (c) { return c.code === prev; })) select.value = prev;
  }

  function applyJumpTypeUI() {
    var dlg = document.getElementById('jump-dialog');
    if (!dlg) return;
    var typeBtns = dlg.querySelectorAll('[data-jump-type]');
    for (var i = 0; i < typeBtns.length; i++) {
      var b = typeBtns[i];
      var active = b.dataset.jumpType === jumpState.type;
      b.classList.toggle('is-active', active);
      b.setAttribute('aria-pressed', active ? 'true' : 'false');
    }
  }

  function populateJumpOverview() {
    var list = document.getElementById('jump-overview-list');
    var meta = document.getElementById('jump-overview-meta');
    if (!list || !meta) return;
    var chapters = sortedChapters();
    var total = getTotal();
    meta.textContent = '已答 ' + countAnswered() + '/' + total;
    list.replaceChildren();
    for (var i = 0; i < chapters.length; i++) {
      var ch = chapters[i];
      var totals = 0;
      var answered = 0;
      for (var j = 0; j < state.catalog.length; j++) {
        var it = state.catalog[j];
        if (it.chapter_code !== ch.code || it.active === false) continue;
        totals++;
        if (it.attempts > 0) answered++;
      }
      if (!totals && typeof ch.count === 'number') totals = ch.count;
      list.append(el('li', { class: 'overview-item' },
        el('div', { class: 'overview-row' },
          el('span', { class: 'overview-name', text: shortChapterTitle(ch.title) }),
          el('span', { class: 'overview-num', text: '已答 ' + answered + '/' + totals })
        ),
        makeProgress(totals, answered, 'progress-thin', ch.title + ' 已答 ' + answered + '/' + totals)
      ));
    }
  }

  function openJumpDialog() {
    if (state.route !== '/' || !booted) return;
    var dlg = document.getElementById('jump-dialog');
    if (!dlg) return;
    var chapterEl = document.getElementById('jump-chapter');
    var numberEl = document.getElementById('jump-number');
    var hashEl = document.getElementById('jump-hash');
    var errChapter = document.getElementById('jump-error-chapter');
    var errHash = document.getElementById('jump-error-hash');
    populateJumpChapters();
    var q = state.q;
    if (q && q.phase === 'ready' && q.question) {
      if (chapterEl) chapterEl.value = q.question.chapter.code;
      jumpState.type = q.question.type === 'multi' ? 'multi' : 'single';
    } else if (q && q.qid && state.byId.has(q.qid)) {
      var it = state.byId.get(q.qid);
      if (chapterEl) chapterEl.value = it.chapter_code;
      jumpState.type = it.type === 'multi' ? 'multi' : 'single';
    }
    applyJumpTypeUI();
    updateJumpHint();
    if (numberEl) numberEl.value = '';
    if (hashEl) hashEl.value = '';
    if (errChapter) errChapter.textContent = '';
    if (errHash) errHash.textContent = '';
    jumpState.tab = 'chapter';
    var tabs = dlg.querySelectorAll('[data-jump-tab]');
    for (var i = 0; i < tabs.length; i++) {
      var t = tabs[i];
      var active = t.dataset.jumpTab === 'chapter';
      t.classList.toggle('is-active', active);
      t.setAttribute('aria-selected', active ? 'true' : 'false');
    }
    var formChapter = document.getElementById('jump-panel-chapter');
    var formHash = document.getElementById('jump-panel-hash');
    if (formChapter) formChapter.hidden = false;
    if (formHash) formHash.hidden = true;
    populateJumpOverview();
    openDialog(dlg);
    if (numberEl) { try { numberEl.focus(); } catch (e) { /* ignore */ } }
  }

  function performJump(qid) {
    var it = state.byId.get(qid);
    var dlg = document.getElementById('jump-dialog');
    if (dlg) closeDialog(dlg);
    if (!it) return;
    state.summary = false;
    startSequentialLoad(qid, {
      saveProgress: true,
      fromNav: true,
      announceText: '已跳转到 ' + shortChapterTitle(chapterTitle(it.chapter_code)) + ' ' + typeLabel(it.type) + ' 第 ' + it.number + ' 题'
    });
  }

  /* ---------------- 模考首页 ---------------- */

  function defaultExamForm() {
    var chapters = sortedChapters().map(function (ch) { return ch.code; });
    return { chapters: chapters, duration: '45', singleCount: '20', multiCount: '10', error: '' };
  }

  function ensureExamForm() {
    if (!state.examForm) state.examForm = defaultExamForm();
    var all = examChapterStats();
    var valid = {};
    for (var i = 0; i < all.length; i++) valid[all[i].code] = true;
    var cleaned = [];
    var raw = Array.isArray(state.examForm.chapters) ? state.examForm.chapters : [];
    for (var j = 0; j < raw.length; j++) {
      var c = raw[j];
      if (valid[c] && cleaned.indexOf(c) === -1) cleaned.push(c);
    }
    state.examForm.chapters = cleaned;
    return state.examForm;
  }

  function examFormChapterStats(selectedCodes) {
    var all = examChapterStats();
    var sel = {};
    for (var i = 0; i < selectedCodes.length; i++) sel[selectedCodes[i]] = true;
    var out = { total: 0, single: 0, multi: 0 };
    for (var j = 0; j < all.length; j++) {
      if (!sel[all[j].code]) continue;
      out.total += all[j].total;
      out.single += all[j].single;
      out.multi += all[j].multi;
    }
    return out;
  }

  function validateExamForm() {
    var f = ensureExamForm();
    var errors = [];
    var ordered = examChapterStats();
    var selectedMap = {};
    for (var i = 0; i < f.chapters.length; i++) selectedMap[f.chapters[i]] = true;
    var chaptersInOrder = [];
    for (var j = 0; j < ordered.length; j++) {
      if (selectedMap[ordered[j].code]) chaptersInOrder.push(ordered[j].code);
    }
    if (!chaptersInOrder.length) errors.push('请至少选择一个考试章节');

    var duration = parseStrictInt(f.duration);
    if (duration === null || duration < 1 || duration > 300) errors.push('考试时间需为 1–300 分钟的整数');

    var sc = parseStrictInt(f.singleCount);
    var mc = parseStrictInt(f.multiCount);
    var countsOk = sc !== null && mc !== null && sc >= 0 && sc <= 500 && mc >= 0 && mc <= 500;
    if (!countsOk) errors.push('单选题与多选题数量需为 0–500 的整数');
    var total = (sc !== null && mc !== null) ? (sc + mc) : null;
    if (countsOk && (total < 1 || total > 500)) errors.push('单选与多选数量之和需为 1–500 题');

    var avail = examFormChapterStats(chaptersInOrder);
    var quota = null;
    if (countsOk && total >= 1 && total <= 500) {
      quota = { single: sc, multi: mc };
      if (chaptersInOrder.length) {
        if (sc > avail.single) {
          errors.push('所选章节范围内单选题只有 ' + avail.single + ' 道，不足 ' + sc + ' 道');
        }
        if (mc > avail.multi) {
          errors.push('所选章节范围内多选题只有 ' + avail.multi + ' 道，不足 ' + mc + ' 道');
        }
      }
    }
    return {
      ok: errors.length === 0,
      errors: errors,
      data: {
        chapters: chaptersInOrder,
        duration_minutes: duration,
        single_count: sc,
        multi_count: mc
      },
      quota: quota,
      avail: avail,
      count: total
    };
  }

  function buildChips(options, current, action, dataKey, label) {
    var row = el('div', { class: 'chip-row', role: 'group', 'aria-label': label });
    for (var i = 0; i < options.length; i++) {
      var v = String(options[i]);
      var on = v === String(current);
      var attrs = { type: 'button', class: 'chip' + (on ? ' is-active' : ''), 'data-action': action, 'aria-pressed': on ? 'true' : 'false', text: v };
      attrs[dataKey] = v;
      row.append(el('button', attrs));
    }
    return row;
  }

  function onExamChapterChange(ev) {
    var f = ensureExamForm();
    var code = ev.target.value;
    f.error = '';
    var idx = f.chapters.indexOf(code);
    if (ev.target.checked) {
      if (idx === -1) f.chapters.push(code);
    } else if (idx !== -1) {
      f.chapters.splice(idx, 1);
    }
    updateExamFormUI();
  }

  function buildExamForm() {
    var f = ensureExamForm();
    var chapters = examChapterStats();
    var form = el('form', { class: 'card exam-setup', id: 'exam-form', novalidate: true, 'aria-labelledby': 'exam-setup-title' });
    form.addEventListener('submit', function (ev) {
      ev.preventDefault();
      startExam();
    });
    form.append(el('div', { class: 'exam-setup-head' },
      el('h2', { class: 'section-title', id: 'exam-setup-title', text: '组卷模考' }),
      el('p', { class: 'section-sub', text: '自选章节、时长，并直接指定单选题与多选题各自的数量（某一类可填 0），系统随机抽题并打乱顺序；作答中不显示正误，交卷后统一出分与逐题回顾。' })
    ));

    var chapterField = el('div', { class: 'field exam-field' },
      el('div', { class: 'field-head' },
        el('span', { class: 'field-label', text: '考试章节（可多选）' }),
        el('div', { class: 'field-quick' },
          el('button', { type: 'button', class: 'btn btn-ghost btn-minor', 'data-action': 'exam-chapters-all', text: '全选' }),
          el('button', { type: 'button', class: 'btn btn-ghost btn-minor', 'data-action': 'exam-chapters-none', text: '清空' })
        )
      )
    );
    var chapterList = el('div', { class: 'chapter-list', role: 'group', 'aria-label': '考试章节' });
    for (var i = 0; i < chapters.length; i++) {
      var ch = chapters[i];
      var input = el('input', {
        type: 'checkbox',
        class: 'check-input',
        name: 'exam-chapter',
        value: ch.code,
        'data-exam-chapter': ch.code,
        checked: f.chapters.indexOf(ch.code) !== -1
      });
      input.checked = f.chapters.indexOf(ch.code) !== -1;
      input.addEventListener('change', onExamChapterChange);
      chapterList.append(el('label', { class: 'check-row' },
        input,
        el('span', { class: 'check-body' },
          el('span', { class: 'check-title', text: ch.title }),
          el('span', { class: 'check-meta', text: '共 ' + ch.total + ' 题 · 单选 ' + ch.single + ' / 多选 ' + ch.multi })
        )
      ));
    }
    chapterField.append(chapterList);
    form.append(chapterField);

    var durationInput = el('input', {
      id: 'exam-duration',
      class: 'input',
      type: 'number',
      inputmode: 'numeric',
      min: '1',
      max: '300',
      step: '1',
      value: f.duration,
      autocomplete: 'off'
    });
    durationInput.addEventListener('input', function () {
      f.duration = durationInput.value;
      f.error = '';
      updateExamFormUI();
    });
    form.append(el('div', { class: 'field exam-field' },
      el('label', { class: 'field-label', for: 'exam-duration', text: '考试时间（分钟）' }),
      durationInput,
      buildChips(EXAM_TIME_OPTIONS, parseStrictInt(f.duration) !== null ? String(parseStrictInt(f.duration)) : f.duration, 'exam-quick-time', 'data-value', '考试时间快捷选项')
    ));

    var singleInput = el('input', {
      id: 'exam-setup-single',
      class: 'input',
      type: 'number',
      inputmode: 'numeric',
      min: '0',
      max: '500',
      step: '1',
      value: f.singleCount,
      autocomplete: 'off'
    });
    var multiInput = el('input', {
      id: 'exam-setup-multi',
      class: 'input',
      type: 'number',
      inputmode: 'numeric',
      min: '0',
      max: '500',
      step: '1',
      value: f.multiCount,
      autocomplete: 'off'
    });
    singleInput.addEventListener('input', function () {
      f.singleCount = singleInput.value;
      f.error = '';
      updateExamFormUI();
    });
    multiInput.addEventListener('input', function () {
      f.multiCount = multiInput.value;
      f.error = '';
      updateExamFormUI();
    });

    form.append(el('div', { class: 'field exam-field' },
      el('span', { class: 'field-label', text: '题型数量（直接指定各题型题数，可为 0）' }),
      el('div', { class: 'ratio-row' },
        el('label', { class: 'ratio-col', for: 'exam-setup-single' },
          el('span', { class: 'ratio-sub', text: '单选题数量' }),
          singleInput,
          buildChips(EXAM_SINGLE_OPTIONS, parseStrictInt(f.singleCount) !== null ? String(parseStrictInt(f.singleCount)) : f.singleCount, 'exam-quick-single', 'data-value', '单选题数量快捷选项')
        ),
        el('label', { class: 'ratio-col', for: 'exam-setup-multi' },
          el('span', { class: 'ratio-sub', text: '多选题数量' }),
          multiInput,
          buildChips(EXAM_MULTI_OPTIONS, parseStrictInt(f.multiCount) !== null ? String(parseStrictInt(f.multiCount)) : f.multiCount, 'exam-quick-multi', 'data-value', '多选题数量快捷选项')
        )
      )
    ));

    form.append(el('div', { class: 'exam-preview', id: 'exam-preview', 'aria-live': 'off' }));
    form.append(el('p', { class: 'form-error exam-form-error', id: 'exam-form-error', role: 'status', 'aria-live': 'polite' }));
    form.append(el('button', {
      type: 'submit',
      class: 'btn btn-primary btn-block btn-lg exam-start-btn',
      id: 'exam-start-btn',
      text: '开始模考'
    }));
    return form;
  }

  function buildExamPreview(v, f) {
    var frag = document.createDocumentFragment();
    var stats = examFormChapterStats(f.chapters);
    var items = [];
    if (!f.chapters.length) {
      items.push({ tone: 'bad', text: '尚未选择考试章节' });
    } else {
      items.push({ tone: '', text: '已选 ' + f.chapters.length + ' 个章节 · 范围内共 ' + stats.total + ' 题（单选 ' + stats.single + '，多选 ' + stats.multi + '）' });
    }
    if (v.quota && v.count) {
      items.push({ tone: '', text: '本卷共 ' + v.count + ' 题 = 单选 ' + v.quota.single + ' 题 + 多选 ' + v.quota.multi + ' 题' });
      if (f.chapters.length) {
        if (v.quota.single > stats.single) {
          items.push({ tone: 'bad', text: '单选不足：需要 ' + v.quota.single + ' 道，范围内只有 ' + stats.single + ' 道' });
        } else {
          items.push({ tone: 'ok', text: '单选 ' + v.quota.single + ' 题 / 范围可用 ' + stats.single + ' 题' });
        }
        if (v.quota.multi > stats.multi) {
          items.push({ tone: 'bad', text: '多选不足：需要 ' + v.quota.multi + ' 道，范围内只有 ' + stats.multi + ' 道' });
        } else {
          items.push({ tone: 'ok', text: '多选 ' + v.quota.multi + ' 题 / 范围可用 ' + stats.multi + ' 题' });
        }
      }
    } else {
      items.push({ tone: 'bad', text: '请填写有效的单选题数量与多选题数量（各 0–500 题，合计 1–500 题）' });
    }
    for (var i = 0; i < items.length; i++) {
      frag.append(el('p', { class: 'preview-line' + (items[i].tone ? ' is-' + items[i].tone : ''), text: items[i].text }));
    }
    return frag;
  }

  function updateExamFormUI() {
    var f = ensureExamForm();
    var v = validateExamForm();
    var durEl = document.getElementById('exam-duration');
    if (durEl && durEl.value !== f.duration) durEl.value = f.duration;
    var singleEl = document.getElementById('exam-setup-single');
    if (singleEl && singleEl.value !== f.singleCount) singleEl.value = f.singleCount;
    var multiEl = document.getElementById('exam-setup-multi');
    if (multiEl && multiEl.value !== f.multiCount) multiEl.value = f.multiCount;

    var checks = document.querySelectorAll('[data-exam-chapter]');
    for (var c = 0; c < checks.length; c++) {
      checks[c].checked = f.chapters.indexOf(checks[c].value) !== -1;
    }
    var timeChips = document.querySelectorAll('[data-action="exam-quick-time"]');
    for (var t = 0; t < timeChips.length; t++) {
      var onT = timeChips[t].dataset.value === String(parseStrictInt(f.duration));
      timeChips[t].classList.toggle('is-active', onT);
      timeChips[t].setAttribute('aria-pressed', onT ? 'true' : 'false');
    }
    var singleChips = document.querySelectorAll('[data-action="exam-quick-single"]');
    for (var qn = 0; qn < singleChips.length; qn++) {
      var onS = singleChips[qn].dataset.value === String(parseStrictInt(f.singleCount));
      singleChips[qn].classList.toggle('is-active', onS);
      singleChips[qn].setAttribute('aria-pressed', onS ? 'true' : 'false');
    }
    var multiChips = document.querySelectorAll('[data-action="exam-quick-multi"]');
    for (var qm = 0; qm < multiChips.length; qm++) {
      var onM = multiChips[qm].dataset.value === String(parseStrictInt(f.multiCount));
      multiChips[qm].classList.toggle('is-active', onM);
      multiChips[qm].setAttribute('aria-pressed', onM ? 'true' : 'false');
    }

    var preview = document.getElementById('exam-preview');
    if (preview) preview.replaceChildren(buildExamPreview(v, f));
    var errEl = document.getElementById('exam-form-error');
    if (errEl) errEl.textContent = f.error || (v.ok ? '' : v.errors[0]);
    var startBtn = document.getElementById('exam-start-btn');
    if (startBtn) {
      startBtn.disabled = !!state.examHome.submitting;
      startBtn.textContent = state.examHome.submitting ? '正在组卷…' : '开始模考';
    }
  }

  function setAllExamChapters(all) {
    var f = ensureExamForm();
    f.error = '';
    if (all) {
      f.chapters = examChapterStats().map(function (ch) { return ch.code; });
    } else {
      f.chapters = [];
    }
    updateExamFormUI();
    announce(all ? '已全选考试章节' : '已清空考试章节');
  }

  function setExamQuick(field, value) {
    var f = ensureExamForm();
    f.error = '';
    f[field] = String(value);
    updateExamFormUI();
  }

  function startExam() {
    if (state.examHome.submitting) return;
    var v = validateExamForm();
    var f = ensureExamForm();
    if (!v.ok) {
      f.error = v.errors[0];
      updateExamFormUI();
      announce(v.errors[0]);
      var errEl = document.getElementById('exam-form-error');
      if (errEl && errEl.scrollIntoView) {
        try { errEl.scrollIntoView({ block: 'center' }); } catch (e) { /* ignore */ }
      }
      return;
    }
    f.error = '';
    state.examHome.submitting = true;
    state.examHome.notice = null;
    updateExamFormUI();
    api('/api/exams', { method: 'POST', body: v.data }).then(function (res) {
      if (state.route !== '/exam') return;
      state.examHome.submitting = false;
      var exam = (res && res.exam) ? res.exam : res;
      if (!exam || !exam.id) {
        f.error = '创建模考失败：返回数据异常，请稍后重试';
        updateExamFormUI();
        return;
      }
      navigate('/exam/take');
    }).catch(function (err) {
      if (state.route !== '/exam') return;
      state.examHome.submitting = false;
      if (err && err.unauthorized) { handleUnauthorized(); return; }
      if (err && (err.status === 409 || err.code === 'exam_in_progress')) {
        var msg = (err && err.message) ? err.message : '已有进行中的模考，请先继续作答或放弃';
        state.examHome.notice = { tone: 'warn', text: msg };
        f.error = '';
        var seq = state.navSeq;
        refreshExamActive(seq, false);
        renderExamHomeView();
        announce(msg);
        return;
      }
      f.error = (err && err.message) ? err.message : '创建模考失败，请稍后重试';
      updateExamFormUI();
      announce(f.error);
    });
  }

  function buildExamActiveCard(exam) {
    var total = typeof exam.question_count === 'number' ? exam.question_count : (Array.isArray(exam.questions) ? exam.questions.length : 0);
    var answered = typeof exam.answered_count === 'number' ? exam.answered_count : 0;
    var remaining = state.examHome.deadlineLocal ? Math.max(0, Math.ceil((state.examHome.deadlineLocal - Date.now()) / 1000)) : (typeof exam.remaining_seconds === 'number' ? exam.remaining_seconds : 0);
    return el('section', { class: 'card exam-active-card', 'aria-labelledby': 'exam-active-title' },
      el('div', { class: 'exam-active-head' },
        el('h2', { class: 'section-title', id: 'exam-active-title', text: '进行中的模考' }),
        el('span', { class: 'badge badge-active', text: '作答中' })
      ),
      el('p', { class: 'exam-active-title', text: exam.title || '模考' }),
      el('div', { class: 'exam-active-meta' },
        el('span', { class: 'exam-active-remaining' + (remaining <= 60 ? ' is-warn' : ''), id: 'exam-active-remaining', text: '剩余 ' + formatClock(remaining) }),
        el('span', { class: 'exam-active-progress-text', text: '已答 ' + answered + '/' + total }),
        el('span', { class: 'exam-active-deadline', text: '截止 ' + formatDateTime(exam.deadline_at) })
      ),
      el('div', { class: 'exam-active-bar' }, makeProgress(total, answered, '', '已答 ' + answered + '/' + total)),
      el('div', { class: 'exam-active-actions' },
        btn('继续作答', 'btn-primary', { action: 'exam-continue' }),
        btn('放弃本次', 'btn-secondary btn-danger-text', { action: 'exam-abandon-open', dataset: { id: exam.id } })
      )
    );
  }

  function buildExamHistoryItem(it) {
    var path = '/exam/result/' + it.id;
    var total = it.question_count || 0;
    var correct = typeof it.correct_count === 'number' ? it.correct_count : 0;
    var metaParts = [];
    if (it.submitted_at) metaParts.push(formatShortDateTime(it.submitted_at));
    metaParts.push('答对 ' + correct + '/' + total);
    if (typeof it.elapsed_seconds === 'number') metaParts.push('用时 ' + formatUsedTime(it.elapsed_seconds));
    if (it.submit_reason === 'timeout') metaParts.push('超时自动交卷');
    return el('a', { class: 'exam-hist-item', href: path, 'data-link': path },
      el('div', { class: 'exam-hist-score' },
        el('span', { class: 'exam-hist-num', text: it.score_display !== null && it.score_display !== undefined ? String(it.score_display) : '—' }),
        el('span', { class: 'exam-hist-unit', text: '分' })
      ),
      el('div', { class: 'exam-hist-main' },
        el('span', { class: 'exam-hist-title', text: it.title || '模考' }),
        el('span', { class: 'exam-hist-meta', text: metaParts.join(' · ') })
      ),
      el('span', { class: 'wi-chev', 'aria-hidden': 'true', text: '›' })
    );
  }

  function buildExamHistorySection() {
    var eh = state.examHome;
    var sec = el('section', { class: 'exam-history', 'aria-labelledby': 'exam-history-title' },
      el('h2', { class: 'section-title', id: 'exam-history-title', text: '历史成绩' })
    );
    if (eh.historyError) {
      sec.append(el('div', { class: 'notice notice-error', role: 'alert' },
        el('span', { class: 'notice-text', text: '历史成绩加载失败：' + eh.historyError }),
        btn('重试', 'btn-secondary btn-compact', { action: 'retry-exam-home' })
      ));
      return sec;
    }
    if (!eh.historyLoaded) {
      sec.append(el('div', { class: 'inline-loading', role: 'status' },
        el('span', { class: 'spinner spinner-sm', 'aria-hidden': 'true' }),
        el('span', { text: '正在加载历史成绩…' })
      ));
      return sec;
    }
    if (!eh.history.length) {
      sec.append(el('p', { class: 'empty-inline', text: '还没有已完成的模考，完成一场后成绩会显示在这里。' }));
      return sec;
    }
    var list = el('div', { class: 'exam-hist-list' });
    for (var i = 0; i < eh.history.length; i++) list.append(buildExamHistoryItem(eh.history[i]));
    sec.append(list);
    return sec;
  }

  function renderExamHomeView() {
    if (!booted) return;
    buildTopbarExamHome();
    var view = document.getElementById('view');
    hideBottombar();
    var eh = state.examHome;
    if (eh.phase === 'loading' || eh.phase === 'idle') {
      view.replaceChildren(buildLoadingBox('正在加载模考信息…'));
      return;
    }
    if (eh.phase === 'error') {
      view.replaceChildren(buildErrorBox('模考信息加载失败，请检查服务', 'retry-exam-home'));
      return;
    }
    var frag = document.createDocumentFragment();
    if (eh.notice) {
      var toneCls = eh.notice.tone === 'error' ? 'notice-error' : (eh.notice.tone === 'warn' ? 'notice-warn' : 'notice-info');
      frag.append(el('div', { class: 'notice ' + toneCls, role: eh.notice.tone === 'error' ? 'alert' : 'status', text: eh.notice.text }));
    }
    if (eh.finalizedId) {
      frag.append(el('div', { class: 'notice notice-warn', role: 'status' },
        el('span', { class: 'notice-text', text: '上一场模考已到时间，已自动交卷。' }),
        el('button', { type: 'button', class: 'btn btn-primary btn-compact', 'data-action': 'goto', 'data-path': '/exam/result/' + eh.finalizedId, text: '查看成绩' })
      ));
    }
    if (eh.activeError) {
      frag.append(el('div', { class: 'notice notice-error', role: 'alert' },
        el('span', { class: 'notice-text', text: '进行中的模考信息加载失败：' + eh.activeError }),
        btn('重试', 'btn-secondary btn-compact', { action: 'retry-exam-home' })
      ));
    } else if (eh.active) {
      frag.append(buildExamActiveCard(eh.active));
    }
    frag.append(buildExamForm());
    frag.append(buildExamHistorySection());
    view.replaceChildren(frag);
    updateExamFormUI();
    if (state.examScrollSetup) {
      state.examScrollSetup = false;
      var formEl = document.getElementById('exam-form');
      if (formEl && formEl.scrollIntoView) {
        try { formEl.scrollIntoView({ block: 'start' }); } catch (e) { /* ignore */ }
      }
    }
  }

  function refreshExamHistory(seq) {
    api('/api/exams?limit=20').then(function (res) {
      if (seq !== state.navSeq) return;
      var eh = state.examHome;
      eh.history = (res && Array.isArray(res.items)) ? res.items : [];
      eh.historyLoaded = true;
      eh.historyError = null;
      if (state.route === '/exam') renderExamHomeView();
    }).catch(function (err) {
      if (seq !== state.navSeq) return;
      if (err && err.unauthorized) { handleUnauthorized(); return; }
      state.examHome.historyError = (err && err.message) ? err.message : '请稍后重试';
      if (state.route === '/exam') renderExamHomeView();
    });
  }

  function refreshExamActive(seq, fromTimer) {
    return api('/api/exams/active').then(function (res) {
      if (seq !== state.navSeq || state.route !== '/exam') return;
      var eh = state.examHome;
      res = res || {};
      eh.active = res.exam || null;
      eh.activeError = null;
      if (res.finalized_exam_id) {
        eh.finalizedId = res.finalized_exam_id;
        if (!eh.notice) eh.notice = { tone: 'warn', text: '上一场模考已到时间，已自动交卷。' };
        if (fromTimer) announce('考试时间已到，已自动交卷');
        refreshExamHistory(seq);
      }
      if (eh.active) {
        var rem = typeof eh.active.remaining_seconds === 'number' ? eh.active.remaining_seconds : 0;
        eh.deadlineLocal = Date.now() + Math.max(0, rem) * 1000;
        startExamHomeTimer();
      } else {
        eh.deadlineLocal = 0;
        if (examHomeTimer) { clearInterval(examHomeTimer); examHomeTimer = null; }
      }
      if (state.route === '/exam') renderExamHomeView();
    }).catch(function (err) {
      if (seq !== state.navSeq) return;
      if (err && err.unauthorized) { handleUnauthorized(); return; }
      state.examHome.activeError = (err && err.message) ? err.message : '请稍后重试';
      if (state.route === '/exam') renderExamHomeView();
    });
  }

  function loadExamHomeData(seq) {
    var pActive = api('/api/exams/active').then(function (res) {
      return { ok: true, data: res || {} };
    }, function (err) {
      return { ok: false, err: err };
    });
    var pList = api('/api/exams?limit=20').then(function (res) {
      return { ok: true, data: res || {} };
    }, function (err) {
      return { ok: false, err: err };
    });
    Promise.all([pActive, pList]).then(function (results) {
      if (seq !== state.navSeq) return;
      var eh = state.examHome;
      var a = results[0];
      var l = results[1];
      if ((!a.ok && a.err && a.err.unauthorized) || (!l.ok && l.err && l.err.unauthorized)) {
        handleUnauthorized();
        return;
      }
      if (!a.ok && !l.ok) {
        eh.phase = 'error';
        renderExamHomeView();
        return;
      }
      eh.phase = 'ready';
      if (a.ok) {
        var aData = a.data || {};
        eh.active = aData.exam || null;
        eh.finalizedId = aData.finalized_exam_id || null;
        eh.activeError = null;
        if (eh.active) {
          var rem = typeof eh.active.remaining_seconds === 'number' ? eh.active.remaining_seconds : 0;
          eh.deadlineLocal = Date.now() + Math.max(0, rem) * 1000;
        } else {
          eh.deadlineLocal = 0;
        }
      } else {
        eh.activeError = (a.err && a.err.message) ? a.err.message : '请稍后重试';
      }
      if (l.ok) {
        var lData = l.data || {};
        eh.history = Array.isArray(lData.items) ? lData.items : [];
        eh.historyLoaded = true;
        eh.historyError = null;
      } else {
        eh.historyError = (l.err && l.err.message) ? l.err.message : '请稍后重试';
      }
      if (state.route === '/exam') {
        renderExamHomeView();
        startExamHomeTimer();
      }
      if (a.ok && eh.finalizedId) refreshExamHistory(seq);
    });
  }

  function startExamHomeTimer() {
    if (examHomeTimer) { clearInterval(examHomeTimer); examHomeTimer = null; }
    var eh = state.examHome;
    if (!eh.active || !eh.deadlineLocal) {
      eh.tickNow = null;
      return;
    }
    var seq = state.navSeq;
    function tick() {
      if (state.route !== '/exam' || seq !== state.navSeq) {
        if (examHomeTimer) { clearInterval(examHomeTimer); examHomeTimer = null; }
        return;
      }
      var left = Math.ceil((eh.deadlineLocal - Date.now()) / 1000);
      if (left < 0) left = 0;
      var remEl = document.getElementById('exam-active-remaining');
      if (remEl) {
        remEl.textContent = '剩余 ' + formatClock(left);
        remEl.classList.toggle('is-warn', left <= 60);
      }
      if (left <= 0) {
        clearInterval(examHomeTimer);
        examHomeTimer = null;
        eh.tickNow = null;
        refreshExamActive(seq, true);
      }
    }
    eh.tickNow = tick;
    tick();
    examHomeTimer = setInterval(tick, 1000);
  }

  function enterExamHome() {
    var seq = ++state.navSeq;
    state.q = null;
    state.summary = false;
    ensureExamForm();
    var eh = state.examHome;
    eh.notice = null;
    eh.finalizedId = null;
    eh.submitting = false;
    eh.activeError = null;
    eh.historyError = null;
    if (state.examFlash) {
      eh.notice = { tone: 'info', text: state.examFlash };
      state.examFlash = null;
    }
    if (eh.phase !== 'ready') eh.phase = 'loading';
    renderExamHomeView();
    loadExamHomeData(seq);
  }

  function openExamAbandonConfirm(examId) {
    if (!examId) return;
    var exam = state.examHome.active;
    var title = exam ? (exam.title || '进行中的模考') : '进行中的模考';
    openConfirm({
      title: '放弃本次模考？',
      desc: '将放弃「' + title + '」，本场考试及其作答记录会被删除，不产生成绩，也不影响错题本。',
      okText: '放弃模考',
      okClass: 'btn-danger',
      cancelText: '继续考试',
      busyText: '正在放弃…',
      onOk: function () {
        return api('/api/exams/' + encodeURIComponent(examId) + '/abandon', { method: 'POST', body: {} }).then(function () {
          if (state.route !== '/exam') return true;
          state.examHome.active = null;
          state.examHome.deadlineLocal = 0;
          state.examHome.notice = { tone: 'info', text: '已放弃本次模考，未产生成绩与错题。' };
          if (examHomeTimer) { clearInterval(examHomeTimer); examHomeTimer = null; }
          announce('已放弃本次模考');
          var seq = state.navSeq;
          refreshExamActive(seq, false);
          refreshExamHistory(seq);
          return true;
        }, function (err) {
          if (err && err.unauthorized) { handleUnauthorized(); return false; }
          if (err && (err.status === 404 || err.status === 409)) {
            var seq = state.navSeq;
            var msg = err.status === 409 ? (err.message || '该场模考已交卷，无法放弃') : '该场模考已不存在';
            state.examHome.notice = { tone: 'warn', text: msg };
            refreshExamActive(seq, false);
            refreshExamHistory(seq);
            return true;
          }
          throw err;
        });
      }
    });
  }

  /* ---------------- 模考作答 ---------------- */

  function countExamAnswered(exam) {
    if (!exam || !Array.isArray(exam.questions)) return 0;
    var n = 0;
    for (var i = 0; i < exam.questions.length; i++) {
      if (exam.questions[i].selected && exam.questions[i].selected.length) n++;
    }
    return n;
  }

  function examQuestionIndex(exam, qid) {
    if (!exam || !Array.isArray(exam.questions)) return -1;
    for (var i = 0; i < exam.questions.length; i++) {
      if (exam.questions[i].id === qid) return i;
    }
    return -1;
  }

  function calibrateExamDeadline(et, remainingSeconds, serverTime) {
    var exam = et && et.exam;
    if (!exam) return;
    if (typeof serverTime === 'number' && typeof exam.deadline_at === 'number') {
      // 以服务端时间校准：remaining = deadline_at - server_time
      et.deadlineLocal = Date.now() + Math.max(0, exam.deadline_at - serverTime) * 1000;
    } else if (typeof remainingSeconds === 'number') {
      et.deadlineLocal = Date.now() + Math.max(0, remainingSeconds) * 1000;
    }
  }

  function examValidKeys(q) {
    var map = {};
    var opts = (q && Array.isArray(q.options)) ? q.options : [];
    for (var i = 0; i < opts.length; i++) map[opts[i].key] = true;
    return map;
  }

  function sanitizeExamSelection(q, raw) {
    var valid = examValidKeys(q);
    var out = [];
    if (Array.isArray(raw)) {
      for (var i = 0; i < raw.length; i++) {
        var k = String(raw[i]).toUpperCase();
        if (valid[k] && out.indexOf(k) === -1) out.push(k);
      }
    }
    out.sort();
    if (q.type !== 'multi' && out.length > 1) out = [out[0]];
    return out;
  }

  function applyExamTakeData(et, exam, pending) {
    var qs = Array.isArray(exam.questions) ? exam.questions : [];
    var normalized = [];
    for (var i = 0; i < qs.length; i++) {
      var src = qs[i];
      var q = {};
      var keys = Object.keys(src);
      for (var k = 0; k < keys.length; k++) q[keys[k]] = src[keys[k]];
      q.selected = sanitizeExamSelection(q, q.selected);
      normalized.push(q);
    }
    exam.questions = normalized;
    et.exam = exam;
    et.idx = 0;
    et.dirty = new Map();
    et.failed = {};
    calibrateExamDeadline(et, exam.remaining_seconds, exam.server_time);
    et.restoredNote = '';
    if (pending && pending.exam && pending.exam.examId === exam.id) {
      var dirty = Array.isArray(pending.exam.dirty) ? pending.exam.dirty : [];
      for (var d = 0; d < dirty.length; d++) {
        var entry = dirty[d];
        if (!entry || !entry.qid) continue;
        var qi = examQuestionIndex(exam, entry.qid);
        if (qi === -1) continue;
        var sel = sanitizeExamSelection(exam.questions[qi], entry.selected);
        et.dirty.set(entry.qid, { selected: sel });
        exam.questions[qi].selected = sel.slice();
      }
      if (typeof pending.exam.idx === 'number' && normalized.length) {
        et.idx = Math.max(0, Math.min(pending.exam.idx, normalized.length - 1));
      }
      if (et.dirty.size) et.restoredNote = '已恢复未保存的答案修改';
    }
    et.phase = 'ready';
    et.saveStatus = et.dirty.size ? 'dirty' : 'saved';
    renderExamTakeView();
    startExamTakeTimer();
    if (et.dirty.size) scheduleExamSave(et);
    announce(et.restoredNote || ('模考作答。已答 ' + countExamAnswered(exam) + '/' + normalized.length + '，第 ' + (et.idx + 1) + ' 题'));
  }

  function enterExamTake() {
    var seq = ++state.navSeq;
    state.q = null;
    state.summary = false;
    state.redoSummary = false;
    var pending = takePending('/exam/take');
    var et = {
      phase: 'loading',
      exam: null,
      idx: 0,
      deadlineLocal: 0,
      panelOpen: false,
      dirty: new Map(),
      failed: {},
      saveStatus: 'idle',
      saving: false,
      savePromise: null,
      debounceTimer: null,
      switching: false,
      submitting: false,
      autoSubmitting: false,
      endingStarted: false,
      examEnded: false,
      examGone: false,
      timeUp: false,
      submitError: '',
      warnAnnounced: false,
      restoredNote: '',
      tickNow: null,
      flushOnLeave: null
    };
    et.flushOnLeave = function () {
      if (et.phase !== 'ready' || !et.exam || et.examEnded || et.examGone) return;
      if (!hasUnsavedExam(et)) return;
      try { flushExamSaves(et).catch(function () { return null; }); } catch (e) { /* ignore */ }
    };
    state.examTake = et;
    renderExamTakeView();
    api('/api/exams/active').then(function (res) {
      if (seq !== state.navSeq || state.examTake !== et) return;
      res = res || {};
      var exam = res.exam || null;
      if (!exam) {
        if (res.finalized_exam_id) {
          state.examFlash = '考试时间已到，已自动交卷。';
          navigate('/exam/result/' + res.finalized_exam_id, { replace: true });
        } else {
          state.examFlash = '当前没有进行中的模考，可在下方组卷开始新模考。';
          navigate('/exam', { replace: true });
        }
        return;
      }
      applyExamTakeData(et, exam, pending);
    }).catch(function (err) {
      if (seq !== state.navSeq || state.examTake !== et) return;
      if (err && err.unauthorized) { handleUnauthorized(); return; }
      if (err && err.status === 404) {
        state.examFlash = '当前没有进行中的模考，可在下方组卷开始新模考。';
        navigate('/exam', { replace: true });
        return;
      }
      et.phase = 'error';
      et.submitError = (err && err.message) ? err.message : '';
      renderExamTakeView();
    });
  }

  function startExamTakeTimer() {
    if (examTakeTimer) { clearInterval(examTakeTimer); examTakeTimer = null; }
    var et = state.examTake;
    if (!et || et.phase !== 'ready' || !et.exam) return;
    var seq = state.navSeq;
    function tick() {
      if (seq !== state.navSeq || state.route !== '/exam/take' || state.examTake !== et || et.phase !== 'ready') {
        if (examTakeTimer) { clearInterval(examTakeTimer); examTakeTimer = null; }
        return;
      }
      if (et.autoSubmitting || et.submitting || et.timeUp) return;
      var left = Math.ceil((et.deadlineLocal - Date.now()) / 1000);
      if (left < 0) left = 0;
      var timerEl = document.getElementById('exam-timer');
      if (timerEl) {
        timerEl.textContent = '剩余 ' + formatClock(left);
        timerEl.classList.toggle('is-warn', left <= 60);
      }
      if (left <= 60 && left > 0 && !et.warnAnnounced) {
        et.warnAnnounced = true;
        announce('剩余时间不足 1 分钟，请尽快完成并交卷');
      }
      if (left <= 0) {
        clearInterval(examTakeTimer);
        examTakeTimer = null;
        et.tickNow = null;
        autoSubmitExam(et);
      }
    }
    et.tickNow = tick;
    tick();
    examTakeTimer = setInterval(tick, 1000);
  }

  function buildExamTakePanel(et, exam) {
    var answered = countExamAnswered(exam);
    var panel = el('section', { class: 'card exam-panel', 'aria-label': '题号面板' },
      el('div', { class: 'exam-panel-head' },
        el('span', { class: 'exam-panel-title', text: '题号面板（已答 ' + answered + '/' + exam.questions.length + '）' }),
        el('span', { class: 'exam-legend' },
          el('span', { class: 'legend-item' }, el('span', { class: 'legend-dot is-answered', 'aria-hidden': 'true' }), '已答'),
          el('span', { class: 'legend-item' }, el('span', { class: 'legend-dot is-current', 'aria-hidden': 'true' }), '当前'),
          el('span', { class: 'legend-item' }, el('span', { class: 'legend-dot', 'aria-hidden': 'true' }), '未答')
        )
      )
    );
    var grid = el('div', { class: 'exam-grid' });
    for (var i = 0; i < exam.questions.length; i++) {
      var qq = exam.questions[i];
      var isAns = !!(qq.selected && qq.selected.length);
      var isCur = i === et.idx;
      grid.append(el('button', {
        type: 'button',
        class: 'exam-grid-btn' + (isAns ? ' is-answered' : '') + (isCur ? ' is-current' : ''),
        'data-action': 'exam-goto',
        'data-index': String(i),
        'aria-current': isCur ? 'true' : 'false',
        'aria-label': '第 ' + (i + 1) + ' 题，' + (isCur ? '当前题，' : '') + (isAns ? '已答' : '未答'),
        text: String(i + 1)
      }));
    }
    panel.append(grid);
    return panel;
  }

  function buildExamTakeCard(et, exam, q) {
    var multi = q.type === 'multi';
    var total = exam.questions.length;
    var locked = !!(et.autoSubmitting || et.submitting || et.timeUp);
    var selectedMap = {};
    var selList = Array.isArray(q.selected) ? q.selected : [];
    for (var s = 0; s < selList.length; s++) selectedMap[selList[s]] = true;

    var card = el('article', { class: 'qcard exam-qcard', 'aria-labelledby': 'stem-text' });
    card.append(el('div', { class: 'qhead' },
      el('div', { class: 'qhead-main' },
        el('span', { class: 'badge badge-type badge-' + q.type, text: typeLabel(q.type) }),
        el('span', { class: 'qtitle', text: shortChapterTitle(q.chapter ? q.chapter.title : '') + ' 第 ' + q.number + ' 题' }),
        el('span', { class: 'qorder', text: '第 ' + (et.idx + 1) + '/' + total + ' 题' })
      )
    ));
    card.append(el('h2', { class: 'stem', id: 'stem-text', tabindex: '-1', text: q.stem }));
    if (multi) {
      card.append(el('p', { class: 'multi-hint' },
        '多选 · 已选 ',
        el('strong', { id: 'exam-multi-count', text: String(selList.length) }),
        ' 项（可选择多个选项）'
      ));
    }
    var optsWrap = el('div', { class: 'options', role: 'group', 'aria-label': '选项' });
    var options = q.options || [];
    for (var i = 0; i < options.length; i++) {
      var o = options[i];
      var sel = !!selectedMap[o.key];
      var optionBtn = el('button', {
        type: 'button',
        class: 'option option-' + (multi ? 'multi' : 'single') + (sel ? ' is-selected' : ''),
        'data-exam-opt': o.key,
        'aria-pressed': sel ? 'true' : 'false',
        'aria-label': o.key + '. ' + o.text + (sel ? '，已选' : '，未选'),
        disabled: locked
      },
        el('span', { class: 'opt-key', 'aria-hidden': 'true', text: o.key }),
        el('span', { class: 'opt-text', text: o.text }),
        el('span', { class: 'opt-mark', text: sel ? (multi ? '✓' : '●') : '' })
      );
      optsWrap.append(optionBtn);
    }
    card.append(optsWrap);
    card.append(el('div', { class: 'exam-card-foot' },
      el('button', { type: 'button', class: 'save-status', id: 'exam-save-status', 'data-action': 'exam-retry-save', 'aria-live': 'polite' }),
      el('button', { type: 'button', class: 'btn btn-ghost btn-minor', 'data-action': 'exam-clear', disabled: locked || selList.length === 0, text: '清空本题' })
    ));
    if (et.autoSubmitting) {
      card.append(el('p', { class: 'exam-autosubmit-note', role: 'status', text: '正在交卷，请稍候…' }));
    }
    return card;
  }

  function renderExamTakeView() {
    if (!booted) return;
    buildTopbarExamTake();
    var view = document.getElementById('view');
    var et = state.examTake;
    if (!et || et.phase === 'loading') {
      hideBottombar();
      view.replaceChildren(buildLoadingBox('正在恢复进行中的模考…'));
      return;
    }
    if (et.phase === 'error') {
      hideBottombar();
      view.replaceChildren(el('div', { class: 'state-box', role: 'alert' },
        el('div', { class: 'state-icon', 'aria-hidden': 'true', text: '!' }),
        el('p', { class: 'state-title', text: '模考加载失败，请检查服务' }),
        btn('重试', 'btn-primary', { action: 'retry-exam-take' }),
        btn('返回模考首页', 'btn-secondary', { action: 'goto', path: '/exam' })
      ));
      return;
    }
    if (et.phase !== 'ready' || !et.exam) {
      hideBottombar();
      view.replaceChildren(buildLoadingBox('正在恢复进行中的模考…'));
      return;
    }
    var exam = et.exam;
    var questions = exam.questions || [];
    if (!questions.length) {
      hideBottombar();
      view.replaceChildren(buildErrorBox('本场模考没有题目，请返回模考首页', 'retry-exam-take'));
      return;
    }
    if (et.idx < 0) et.idx = 0;
    if (et.idx >= questions.length) et.idx = questions.length - 1;
    var q = questions[et.idx];
    var frag = document.createDocumentFragment();
    var note = et.restoredNote;
    et.restoredNote = '';
    if (note) frag.append(el('div', { class: 'notice notice-info', role: 'status', text: note }));
    if (et.submitError) {
      frag.append(el('div', { class: 'notice notice-error', role: 'alert' },
        el('span', { class: 'notice-text', text: et.submitError }),
        btn(et.timeUp ? '重新交卷' : '重试交卷', 'btn-primary btn-compact', { action: 'exam-submit-retry' })
      ));
    }
    if (et.timeUp && !et.submitError) {
      frag.append(el('div', { class: 'notice notice-warn', role: 'status', text: '考试时间已到，正在交卷…' }));
    }
    if (et.panelOpen) frag.append(buildExamTakePanel(et, exam));
    frag.append(buildExamTakeCard(et, exam, q));
    view.replaceChildren(frag);
    renderBottombar();
    updateExamSaveUI(et);
  }

  function updateExamTopbarProgress(et) {
    var exam = et && et.exam;
    if (!exam) return;
    var total = exam.questions.length;
    var answered = countExamAnswered(exam);
    var aEl = document.getElementById('exam-answered-text');
    if (aEl) aEl.textContent = '已答 ' + answered + '/' + total;
    var pEl = document.getElementById('exam-progress');
    if (pEl) {
      pEl.max = String(total > 0 ? total : 1);
      pEl.value = String(Math.min(answered, total > 0 ? total : 1));
      pEl.setAttribute('aria-label', '作答进度 ' + answered + '/' + total);
    }
    var posEl = document.getElementById('exam-pos-text');
    if (posEl) posEl.textContent = total ? ('第 ' + (et.idx + 1) + '/' + total + ' 题') : '第 — 题';
  }

  function updateExamOptionUI(et) {
    var exam = et && et.exam;
    if (!exam || !exam.questions[et.idx]) return;
    var q = exam.questions[et.idx];
    var multi = q.type === 'multi';
    var locked = !!(et.autoSubmitting || et.submitting || et.timeUp);
    var selectedMap = {};
    var selList = q.selected || [];
    for (var s = 0; s < selList.length; s++) selectedMap[selList[s]] = true;

    var card = document.querySelector('.exam-qcard');
    if (card) {
      var btns = card.querySelectorAll('[data-exam-opt]');
      for (var b = 0; b < btns.length; b++) {
        var ob = btns[b];
        var key = ob.dataset.examOpt;
        var sel = !!selectedMap[key];
        ob.classList.toggle('is-selected', sel);
        ob.setAttribute('aria-pressed', sel ? 'true' : 'false');
        ob.disabled = locked;
        var optData = null;
        var options = q.options || [];
        for (var oi = 0; oi < options.length; oi++) {
          if (options[oi].key === key) { optData = options[oi]; break; }
        }
        ob.setAttribute('aria-label', key + '. ' + (optData ? optData.text : '') + (sel ? '，已选' : '，未选'));
        var mark = ob.querySelector('.opt-mark');
        if (mark) mark.textContent = sel ? (multi ? '✓' : '●') : '';
      }
      var clearBtn = card.querySelector('[data-action="exam-clear"]');
      if (clearBtn) clearBtn.disabled = locked || selList.length === 0;
    }
    var countEl = document.getElementById('exam-multi-count');
    if (countEl) countEl.textContent = String(selList.length);
    updateExamTopbarProgress(et);

    var gridBtns = document.querySelectorAll('.exam-grid-btn');
    for (var g = 0; g < gridBtns.length; g++) {
      var gb = gridBtns[g];
      var gi = Number(gb.dataset.index);
      var gq = exam.questions[gi];
      if (!gq) continue;
      var isAns = !!(gq.selected && gq.selected.length);
      var isCur = gi === et.idx;
      gb.classList.toggle('is-answered', isAns);
      gb.classList.toggle('is-current', isCur);
      gb.setAttribute('aria-current', isCur ? 'true' : 'false');
      gb.setAttribute('aria-label', '第 ' + (gi + 1) + ' 题，' + (isCur ? '当前题，' : '') + (isAns ? '已答' : '未答'));
    }
    var panelTitle = document.querySelector('.exam-panel-title');
    if (panelTitle) panelTitle.textContent = '题号面板（已答 ' + countExamAnswered(exam) + '/' + exam.questions.length + '）';
  }

  function updateExamSaveUI(et) {
    var statusEl = document.getElementById('exam-save-status');
    if (!statusEl) return;
    var etNow = state.examTake;
    if (etNow !== et || !et.exam) return;
    statusEl.replaceChildren();
    statusEl.className = 'save-status';
    if (et.saveStatus === 'saving' || et.saveStatus === 'dirty') {
      statusEl.classList.add('is-saving');
      statusEl.append(el('span', { class: 'spinner spinner-xs', 'aria-hidden': 'true' }));
      statusEl.append(el('span', { text: et.saveStatus === 'saving' ? '保存中…' : '待保存…' }));
    } else if (et.saveStatus === 'failed') {
      statusEl.classList.add('is-failed');
      statusEl.append(el('span', { text: '保存失败，点击重试' }));
    } else if (et.saveStatus === 'saved') {
      statusEl.classList.add('is-saved');
      statusEl.append(el('span', { text: '已保存' }));
    } else {
      statusEl.append(el('span', { text: '修改后自动保存' }));
    }
  }

  function hasFailedExam(et) {
    if (!et || !et.failed) return false;
    for (var k in et.failed) {
      if (Object.prototype.hasOwnProperty.call(et.failed, k) && et.failed[k]) return true;
    }
    return false;
  }

  function hasUnsavedExam(et) {
    if (!et) return false;
    return !!((et.dirty && et.dirty.size > 0) || hasFailedExam(et));
  }

  function examPutAnswer(et, qid, selected) {
    var examId = et.exam.id;
    return api('/api/exams/' + encodeURIComponent(examId) + '/answers', {
      method: 'PUT',
      body: { qid: qid, selected: selected }
    }).then(function (res) {
      if (res && et.exam) {
        if (typeof res.server_time === 'number') calibrateExamDeadline(et, res.remaining_seconds, res.server_time);
        else if (typeof res.remaining_seconds === 'number') calibrateExamDeadline(et, res.remaining_seconds, null);
      }
      return { ok: true, res: res };
    }, function (err) {
      return { ok: false, err: err };
    });
  }

  function flushExamSaves(et) {
    if (!et || !et.exam) return Promise.resolve(false);
    if (et.debounceTimer) { clearTimeout(et.debounceTimer); et.debounceTimer = null; }
    if (et.examEnded || et.examGone) return Promise.resolve(false);
    if (et.saving && et.savePromise) {
      return et.savePromise.then(function () {
        if (et.examEnded || et.examGone) return false;
        if (et.dirty && et.dirty.size > 0 && !hasFailedExam(et)) return flushExamSaves(et);
        return !hasUnsavedExam(et);
      }, function () {
        return !hasUnsavedExam(et);
      });
    }
    if (!et.dirty || et.dirty.size === 0) {
      return Promise.resolve(!hasUnsavedExam(et));
    }
    var batch = [];
    et.dirty.forEach(function (entry, qid) {
      batch.push({ qid: qid, selected: entry.selected.slice() });
    });
    et.dirty.clear();
    et.saving = true;
    et.saveStatus = 'saving';
    updateExamSaveUI(et);
    var failedNow = false;
    var chain = Promise.resolve();
    batch.forEach(function (job, jobIndex) {
      chain = chain.then(function () {
        if (et.examEnded || et.examGone) return null;
        return examPutAnswer(et, job.qid, job.selected).then(function (r) {
          if (r.ok) {
            if (!et.dirty.has(job.qid)) delete et.failed[job.qid];
            return;
          }
          var err = r.err;
          if (err && err.unauthorized) {
            // 401 跳登录前，把本批尚未落库的修改放回 dirty，便于重登后恢复并继续保存
            for (var rem = jobIndex; rem < batch.length; rem++) {
              if (!et.dirty.has(batch[rem].qid)) {
                et.dirty.set(batch[rem].qid, { selected: batch[rem].selected.slice() });
              }
            }
            et.examGone = true;
            handleUnauthorized();
            return;
          }
          if (err && (err.status === 409 || err.status === 404)) {
            et.examEnded = true;
            handleExamEnded(et, err);
            return;
          }
          failedNow = true;
          et.failed[job.qid] = true;
          if (!et.dirty.has(job.qid)) et.dirty.set(job.qid, { selected: job.selected.slice() });
        });
      });
    });
    var p = chain.then(function () {
      et.saving = false;
      et.savePromise = null;
      if (et.examEnded || et.examGone) {
        return false;
      }
      if (failedNow || hasFailedExam(et)) {
        et.saveStatus = 'failed';
        updateExamSaveUI(et);
        if (!et.autoSubmitting && !et.submitting) announce('答案保存失败，请点击重试');
        return false;
      }
      if (et.dirty.size > 0) {
        return flushExamSaves(et);
      }
      et.saveStatus = 'saved';
      updateExamSaveUI(et);
      return true;
    });
    et.savePromise = p;
    return p;
  }

  function scheduleExamSave(et) {
    if (!et || et.phase !== 'ready') return;
    et.saveStatus = 'dirty';
    updateExamSaveUI(et);
    if (et.debounceTimer) clearTimeout(et.debounceTimer);
    var seq = state.navSeq;
    et.debounceTimer = setTimeout(function () {
      et.debounceTimer = null;
      if (seq !== state.navSeq || state.examTake !== et || et.phase !== 'ready') return;
      if (et.examEnded || et.examGone || et.autoSubmitting || et.submitting) return;
      flushExamSaves(et);
    }, EXAM_SAVE_DEBOUNCE_MS);
  }

  function applyExamSelection(et, q, next) {
    q.selected = next.slice();
    et.dirty.set(q.id, { selected: next.slice() });
    delete et.failed[q.id];
    updateExamOptionUI(et);
    scheduleExamSave(et);
    if (next.length) {
      announce((q.type === 'multi' ? '多选' : '单选') + '已选 ' + next.join(''));
    } else {
      announce('已清空本题选择');
    }
  }

  function examToggleOption(key) {
    var et = state.examTake;
    if (!et || et.phase !== 'ready' || !et.exam) return;
    if (et.autoSubmitting || et.submitting || et.switching || et.timeUp || et.examEnded || et.examGone) return;
    var q = et.exam.questions[et.idx];
    if (!q) return;
    var valid = false;
    var options = q.options || [];
    for (var i = 0; i < options.length; i++) {
      if (options[i].key === key) { valid = true; break; }
    }
    if (!valid) return;
    var cur = Array.isArray(q.selected) ? q.selected.slice() : [];
    var next;
    if (q.type === 'multi') {
      var idx = cur.indexOf(key);
      if (idx !== -1) cur.splice(idx, 1);
      else cur.push(key);
      next = sortKeys(cur);
    } else {
      next = [key];
    }
    applyExamSelection(et, q, next);
  }

  function examClearCurrent() {
    var et = state.examTake;
    if (!et || et.phase !== 'ready' || !et.exam) return;
    if (et.autoSubmitting || et.submitting || et.switching || et.timeUp || et.examEnded || et.examGone) return;
    var q = et.exam.questions[et.idx];
    if (!q || !q.selected || !q.selected.length) return;
    applyExamSelection(et, q, []);
  }

  function retryExamSave() {
    var et = state.examTake;
    if (!et || et.phase !== 'ready' || et.autoSubmitting || et.submitting || et.timeUp) return;
    if (!hasUnsavedExam(et)) {
      et.saveStatus = 'saved';
      updateExamSaveUI(et);
      return;
    }
    flushExamSaves(et);
  }

  function examSwitchTo(idx, opts) {
    opts = opts || {};
    var et = state.examTake;
    if (!et || et.phase !== 'ready' || !et.exam) return;
    if (et.autoSubmitting || et.submitting || et.switching || et.examEnded || et.examGone) return;
    var n = et.exam.questions.length;
    if (idx < 0 || idx >= n) return;
    var mySeq = state.navSeq;
    et.switching = true;
    renderBottombar();
    flushExamSaves(et).then(function (ok) {
      if (state.examTake !== et || mySeq !== state.navSeq || state.route !== '/exam/take') return;
      et.switching = false;
      if (et.examEnded || et.examGone) return;
      if (!ok) {
        updateExamSaveUI(et);
        renderExamTakeView();
        announce('答案尚未保存成功，请点击“保存失败，点击重试”后再切换题目');
        return;
      }
      et.idx = idx;
      if (opts.closePanel) et.panelOpen = false;
      renderExamTakeView();
      window.scrollTo(0, 0);
      announce('第 ' + (idx + 1) + '/' + n + ' 题');
      var stem = document.getElementById('stem-text');
      if (stem) { try { stem.focus({ preventScroll: true }); } catch (e) { /* ignore */ } }
    });
  }

  function examTogglePanel() {
    var et = state.examTake;
    if (!et || et.phase !== 'ready') return;
    et.panelOpen = !et.panelOpen;
    renderExamTakeView();
    announce(et.panelOpen ? '已展开题号面板' : '已收起题号面板');
  }

  function examLeave() {
    var et = state.examTake;
    if (!et || et.phase !== 'ready' || !et.exam) {
      navigate('/exam');
      return;
    }
    if (et.autoSubmitting) return;
    var mySeq = state.navSeq;
    if (!hasUnsavedExam(et)) {
      navigate('/exam');
      return;
    }
    flushExamSaves(et).then(function (ok) {
      if (state.examTake !== et || mySeq !== state.navSeq) return;
      if (et.examEnded || et.examGone) return;
      if (ok) {
        navigate('/exam');
        return;
      }
      openConfirm({
        title: '答案尚未保存',
        desc: '有修改的答案还没有保存成功。离开后未保存的修改会丢失，但考试不会放弃，剩余时间仍按服务端继续计算。',
        okText: '仍要离开',
        okClass: 'btn-danger',
        cancelText: '留下来重试',
        onOk: function () {
          if (state.examTake === et) {
            et.dirty.clear();
            et.failed = {};
          }
          navigate('/exam');
          return true;
        }
      });
    });
  }

  function handleExamEnded(et, err) {
    if (!et) return;
    et.examEnded = true;
    if (examTakeTimer) { clearInterval(examTakeTimer); examTakeTimer = null; }
    et.tickNow = null;
    if (et.debounceTimer) { clearTimeout(et.debounceTimer); et.debounceTimer = null; }
    if (et.autoSubmitting) return; // 计时到点流程会继续 POST submit
    if (et.endingStarted) return;
    et.endingStarted = true;
    et.autoSubmitting = true;
    et.submitError = '';
    var code = err && err.code;
    var msg = code === 'exam_expired' ? '考试时间已到，正在自动交卷…' : (code === 'exam_submitted' ? '本场模考已交卷，正在打开成绩…' : '考试已结束，正在打开成绩…');
    announce(msg);
    if (state.route === '/exam/take' && state.examTake === et) renderExamTakeView();
    submitExamToServer(et, code === 'exam_expired' ? 'timeout' : 'ended');
  }

  function submitExamToServer(et, reason) {
    var examId = et && et.exam ? et.exam.id : null;
    if (!examId) return Promise.resolve(false);
    return api('/api/exams/' + encodeURIComponent(examId) + '/submit', { method: 'POST', body: {} }).then(function (res) {
      var exam = (res && res.exam) ? res.exam : res;
      var id = (exam && exam.id) || examId;
      if (state.examTake !== et) return true;
      et.submitting = false;
      et.autoSubmitting = false;
      state.examTake = null;
      var timedOut = reason === 'timeout' || (exam && exam.submit_reason === 'timeout');
      state.examFlash = timedOut ? '考试时间已到，已自动交卷。' : '';
      navigate('/exam/result/' + id);
      return true;
    }, function (err) {
      if (state.examTake !== et) return false;
      if (err && err.unauthorized) { handleUnauthorized(); return true; }
      if (err && err.status === 404) {
        state.examTake = null;
        state.examFlash = '该场模考已不存在（可能已被放弃）。';
        navigate('/exam');
        return true;
      }
      et.submitting = false;
      et.autoSubmitting = false;
      var left = Math.ceil((et.deadlineLocal - Date.now()) / 1000);
      if (left <= 0) et.timeUp = true;
      et.submitError = reason === 'timeout' || et.timeUp
        ? '自动交卷失败，请点击“重新交卷”重试（已保存的答案不会丢失）'
        : '交卷失败，请检查网络后重试';
      if (state.route === '/exam/take' && state.examTake === et) renderExamTakeView();
      announce(et.submitError);
      return false;
    });
  }

  function autoSubmitExam(et) {
    if (!et || et.phase !== 'ready' || et.autoSubmitting || et.submitting || et.endingStarted) return;
    et.autoSubmitting = true;
    et.submitError = '';
    if (examTakeTimer) { clearInterval(examTakeTimer); examTakeTimer = null; }
    et.tickNow = null;
    renderExamTakeView();
    announce('考试时间到，正在自动交卷');
    flushExamSaves(et).catch(function () { return null; }).then(function () {
      if (state.examTake !== et) return;
      return submitExamToServer(et, 'timeout');
    });
  }

  function retryExamSubmit() {
    var et = state.examTake;
    if (!et || et.phase !== 'ready' || !et.exam) return;
    if (et.autoSubmitting || et.submitting) return;
    et.submitError = '';
    et.autoSubmitting = true;
    if (examTakeTimer) { clearInterval(examTakeTimer); examTakeTimer = null; }
    et.tickNow = null;
    renderExamTakeView();
    submitExamToServer(et, et.timeUp ? 'timeout' : 'manual');
  }

  function openExamSubmitConfirm() {
    var et = state.examTake;
    if (!et || et.phase !== 'ready' || !et.exam) return;
    if (et.submitting || et.autoSubmitting || et.examEnded || et.timeUp) return;
    var total = et.exam.questions.length;
    var answered = countExamAnswered(et.exam);
    var unanswered = Math.max(0, total - answered);
    var desc = unanswered > 0
      ? '还有 ' + unanswered + ' 题未作答（已答 ' + answered + '/' + total + '）。未作答按错误计，并会进入考试错题；交卷后不能修改答案。'
      : '已全部作答（' + answered + '/' + total + '）。交卷后不能修改答案。';
    openConfirm({
      title: '确认交卷？',
      desc: desc,
      okText: '确认交卷',
      okClass: 'btn-primary',
      cancelText: '继续作答',
      busyText: '正在交卷…',
      onOk: function () {
        if (state.examTake !== et) return true;
        et.submitting = true;
        et.submitError = '';
        renderExamTakeView();
        return flushExamSaves(et).then(function (ok) {
          if (state.examTake !== et) return true;
          if (et.examEnded) return true; // 已触发自动交卷/打开成绩流程
          if (!ok) {
            et.submitting = false;
            renderExamTakeView();
            throw new Error('save-failed');
          }
          return submitExamToServer(et, 'manual').then(function (done) {
            if (!done) throw new Error('submit-failed');
            return true;
          });
        });
      }
    });
  }

  function onExamKeydown(ev) {
    var et = state.examTake;
    if (!et || et.phase !== 'ready' || !et.exam) return;
    if (et.autoSubmitting || et.submitting || et.switching || et.timeUp) return;
    var k = (ev.key || '').toLowerCase();
    var key = null;
    if (k.length === 1 && k >= 'a' && k <= 'e') key = k.toUpperCase();
    else if (k.length === 1 && k >= '1' && k <= '5') key = String.fromCharCode(65 + (Number(k) - 1));
    if (key) {
      var q = et.exam.questions[et.idx];
      var exists = false;
      var options = (q && q.options) ? q.options : [];
      for (var i = 0; i < options.length; i++) {
        if (options[i].key === key) { exists = true; break; }
      }
      if (!exists) return;
      ev.preventDefault();
      examToggleOption(key);
      return;
    }
    if (ev.key === 'ArrowLeft') {
      ev.preventDefault();
      examSwitchTo(et.idx - 1);
    } else if (ev.key === 'ArrowRight') {
      ev.preventDefault();
      examSwitchTo(et.idx + 1);
    }
  }

  /* ---------------- 模考成绩页 ---------------- */

  function enterExamResult(path) {
    var m = EXAM_RESULT_RE.exec(path || '');
    var id = m ? m[1] : null;
    var seq = ++state.navSeq;
    state.q = null;
    state.summary = false;
    state.examResult = { phase: 'loading', id: id, exam: null, filter: null };
    renderExamResultView();
    if (!id) {
      state.examResult.phase = 'notfound';
      renderExamResultView();
      return;
    }
    api('/api/exams/' + encodeURIComponent(id)).then(function (res) {
      if (seq !== state.navSeq) return;
      var exam = (res && res.exam) ? res.exam : res;
      if (!exam || !exam.id) {
        state.examResult.phase = 'error';
        renderExamResultView();
        return;
      }
      if (exam.status === 'in_progress') {
        state.examResult = { phase: 'inprogress', id: id, exam: exam, filter: null };
        renderExamResultView();
        return;
      }
      var questions = Array.isArray(exam.questions) ? exam.questions : [];
      var wrongN = 0;
      for (var i = 0; i < questions.length; i++) {
        if (questions[i].result !== 'correct') wrongN++;
      }
      state.examResult = { phase: 'ready', id: id, exam: exam, filter: wrongN > 0 ? 'wrong' : 'all' };
      renderExamResultView();
    }).catch(function (err) {
      if (seq !== state.navSeq) return;
      if (err && err.unauthorized) { handleUnauthorized(); return; }
      state.examResult.phase = (err && err.status === 404) ? 'notfound' : 'error';
      renderExamResultView();
    });
  }

  function buildExamReviewCard(q, index) {
    var selected = sortKeys(Array.isArray(q.selected) ? q.selected : []);
    var answerKeys = sortKeys(Array.isArray(q.answer_keys) ? q.answer_keys : []);
    var result = q.result;
    if (result !== 'correct' && result !== 'wrong' && result !== 'unanswered') {
      if (q.is_correct === true) result = 'correct';
      else if (selected.length) result = 'wrong';
      else result = 'unanswered';
    }
    var statusMap = {
      correct: ['正确', 'badge-result-correct'],
      wrong: ['错误', 'badge-result-wrong'],
      unanswered: ['未答', 'badge-result-unanswered']
    };
    var multi = q.type === 'multi';
    var optsWrap = el('div', { class: 'options review-options', role: 'group', 'aria-label': '选项与正确答案' });
    var options = q.options || [];
    for (var i = 0; i < options.length; i++) {
      var o = options[i];
      var inAns = answerKeys.indexOf(o.key) !== -1;
      var picked = selected.indexOf(o.key) !== -1;
      var cls = '';
      var mark = '';
      var verdict = '';
      if (inAns && picked) {
        cls = 'is-correct';
        mark = '✓ 正确答案（你选）';
        verdict = '正确答案，你选择了此项';
      } else if (inAns) {
        cls = 'is-correct';
        mark = '✓ 正确答案';
        verdict = '正确答案';
      } else if (picked) {
        cls = 'is-wrong';
        mark = '✗ 你的选择';
        verdict = '你的选择，错误';
      } else {
        cls = 'is-muted';
        verdict = '未选择';
      }
      optsWrap.append(el('div', {
        class: 'option option-review option-' + (multi ? 'multi' : 'single') + (cls ? ' ' + cls : ''),
        'aria-label': o.key + '. ' + o.text + '，' + verdict
      },
        el('span', { class: 'opt-key', 'aria-hidden': 'true', text: o.key }),
        el('span', { class: 'opt-text', text: o.text }),
        el('span', { class: 'opt-mark', text: mark })
      ));
    }
    var chapter = shortChapterTitle(q.chapter && q.chapter.title ? q.chapter.title : '');
    return el('article', { class: 'card review-card review-' + result },
      el('div', { class: 'qhead' },
        el('div', { class: 'qhead-main' },
          el('span', { class: 'badge badge-type badge-' + q.type, text: typeLabel(q.type) }),
          el('span', { class: 'qtitle', text: '第 ' + (index + 1) + ' 题' }),
          el('span', { class: 'qorder', text: chapter + ' 原题号 ' + q.number })
        ),
        el('div', { class: 'qhead-side' },
          el('span', { class: 'badge ' + statusMap[result][1], text: statusMap[result][0] })
        )
      ),
      el('h3', { class: 'review-stem', text: q.stem || '' }),
      optsWrap,
      el('div', { class: 'review-ans' },
        el('span', {}, '你的答案 ', el('strong', { text: selected.length ? selected.join('') : '未作答' })),
        el('span', { class: 'wi-dot', 'aria-hidden': 'true', text: '·' }),
        el('span', {}, '正确答案 ', el('strong', { text: answerKeys.length ? answerKeys.join('') : '—' }))
      )
    );
  }

  function buildExamResultContent() {
    var er = state.examResult;
    var exam = er.exam;
    var questions = Array.isArray(exam.questions) ? exam.questions : [];
    var result = (exam.result && typeof exam.result === 'object') ? exam.result : {};
    var scoreDisplay = result.score_display;
    if (scoreDisplay === null || scoreDisplay === undefined) scoreDisplay = exam.score_display;
    if (scoreDisplay === null || scoreDisplay === undefined) scoreDisplay = exam.score !== null && exam.score !== undefined ? exam.score : '—';
    var correctN = 0;
    var wrongN = 0;
    var unansweredN = 0;
    for (var i = 0; i < questions.length; i++) {
      var r = questions[i].result;
      if (r !== 'correct' && r !== 'wrong' && r !== 'unanswered') {
        if (questions[i].is_correct === true) r = 'correct';
        else if (questions[i].selected && questions[i].selected.length) r = 'wrong';
        else r = 'unanswered';
      }
      if (r === 'correct') correctN++;
      else if (r === 'unanswered') unansweredN++;
      else wrongN++;
    }
    var correct = questions.length ? correctN : (typeof result.correct_count === 'number' ? result.correct_count : (typeof exam.correct_count === 'number' ? exam.correct_count : correctN));
    var wrong = questions.length ? wrongN : (typeof result.wrong_count === 'number' ? result.wrong_count : (typeof exam.wrong_count === 'number' ? exam.wrong_count : wrongN));
    var unanswered = questions.length ? unansweredN : (typeof result.unanswered_count === 'number' ? result.unanswered_count : (typeof exam.unanswered_count === 'number' ? exam.unanswered_count : unansweredN));
    var elapsed = typeof exam.elapsed_seconds === 'number' ? exam.elapsed_seconds : (exam.submitted_at && exam.started_at ? Math.max(0, exam.submitted_at - exam.started_at) : 0);
    var submitReason = exam.submit_reason || result.submit_reason || '';
    var timeout = submitReason === 'timeout';
    var grade = gradeInfo(Number(scoreDisplay));
    var scale = exam.score_scale || result.score_scale || 100;
    var total = questions.length || exam.question_count || 0;
    var wrongTotal = total - correct;
    var filter = er.filter || 'wrong';

    var frag = document.createDocumentFragment();
    frag.append(el('section', { class: 'card result-hero', 'aria-labelledby': 'result-title' },
      el('div', { class: 'result-hero-top' },
        el('h2', { class: 'result-title', id: 'result-title', tabindex: '-1', text: exam.title || '模考成绩' }),
        timeout ? el('span', { class: 'badge badge-timeout', text: '超时自动交卷' }) : null
      ),
      el('div', { class: 'score-row' },
        el('div', { class: 'score-big', 'aria-label': '得分 ' + scoreDisplay + ' 分' },
          el('span', { class: 'score-num', text: String(scoreDisplay) }),
          el('span', { class: 'score-unit', text: '分' })
        ),
        el('span', { class: 'grade-badge ' + grade.cls, text: grade.text })
      ),
      el('p', { class: 'result-meta', text: '共 ' + total + ' 题 · 用时 ' + formatUsedTime(elapsed) + ' · 满分 ' + scale + ' · 交卷时间 ' + formatDateTime(exam.submitted_at) }),
      el('div', { class: 'result-stats' },
        el('div', { class: 'stat stat-correct' }, el('span', { class: 'stat-num', text: String(correct) }), el('span', { class: 'stat-label', text: '正确' })),
        el('div', { class: 'stat stat-wrong' }, el('span', { class: 'stat-num', text: String(wrong) }), el('span', { class: 'stat-label', text: '错误' })),
        el('div', { class: 'stat stat-unanswered' }, el('span', { class: 'stat-num', text: String(unanswered) }), el('span', { class: 'stat-label', text: '未答' }))
      ),
      el('div', { class: 'result-actions' },
        btn('再考一次', 'btn-primary', { action: 'exam-again' }),
        btn('查看考试错题', 'btn-secondary', { action: 'exam-view-wrong' }),
        btn('返回模考首页', 'btn-secondary', { action: 'goto', path: '/exam' })
      )
    ));

    var filterDefs = [
      ['wrong', '错题（含未答）', wrongTotal],
      ['all', '全部', total],
      ['correct', '正确', correct]
    ];
    var seg = el('div', { class: 'seg result-filter', role: 'tablist', 'aria-label': '题目筛选' });
    for (var f = 0; f < filterDefs.length; f++) {
      var fcode = filterDefs[f][0];
      var on = filter === fcode;
      seg.append(el('button', {
        type: 'button',
        class: 'seg-btn' + (on ? ' is-active' : ''),
        role: 'tab',
        'aria-selected': on ? 'true' : 'false',
        'data-action': 'exam-result-filter',
        'data-filter': fcode
      },
        el('span', { text: filterDefs[f][1] }),
        el('span', { class: 'count-badge wrong-tab-count', text: String(filterDefs[f][2]) })
      ));
    }
    frag.append(seg);

    var listWrap = el('div', { class: 'review-list', role: 'tabpanel', 'aria-label': '逐题回顾' });
    var shown = 0;
    for (var j = 0; j < questions.length; j++) {
      var q = questions[j];
      var qr = q.result;
      if (qr !== 'correct' && qr !== 'wrong' && qr !== 'unanswered') {
        qr = q.is_correct === true ? 'correct' : ((q.selected && q.selected.length) ? 'wrong' : 'unanswered');
      }
      if (filter === 'wrong' && qr === 'correct') continue;
      if (filter === 'correct' && qr !== 'correct') continue;
      listWrap.append(buildExamReviewCard(q, j));
      shown++;
    }
    if (!shown) {
      listWrap.append(el('p', { class: 'empty-inline', text: filter === 'correct' ? '本次模考没有答对的题目' : '该筛选下暂无题目' }));
    }
    frag.append(listWrap);
    return frag;
  }

  function renderExamResultView() {
    if (!booted) return;
    buildTopbarExamResult();
    var view = document.getElementById('view');
    hideBottombar();
    var er = state.examResult;
    if (er.phase === 'loading' || er.phase === 'idle') {
      view.replaceChildren(buildLoadingBox('正在加载成绩…'));
      return;
    }
    if (er.phase === 'notfound') {
      view.replaceChildren(el('section', { class: 'empty-card', 'aria-labelledby': 'empty-title' },
        el('div', { class: 'empty-icon', 'aria-hidden': 'true', text: '?' }),
        el('h2', { class: 'empty-title', id: 'empty-title', text: '未找到该场模考' }),
        el('p', { class: 'empty-sub', text: '考试记录不存在，或该场模考已被放弃。' }),
        el('div', { class: 'summary-actions' },
          btn('返回模考首页', 'btn-primary', { action: 'goto', path: '/exam' }),
          btn('再考一次', 'btn-secondary', { action: 'exam-again' })
        )
      ));
      return;
    }
    if (er.phase === 'error') {
      view.replaceChildren(el('div', { class: 'state-box', role: 'alert' },
        el('div', { class: 'state-icon', 'aria-hidden': 'true', text: '!' }),
        el('p', { class: 'state-title', text: '成绩加载失败，请检查服务' }),
        btn('重试', 'btn-primary', { action: 'retry-exam-result' }),
        btn('返回模考首页', 'btn-secondary', { action: 'goto', path: '/exam' })
      ));
      return;
    }
    if (er.phase === 'inprogress') {
      view.replaceChildren(el('section', { class: 'empty-card', 'aria-labelledby': 'empty-title' },
        el('div', { class: 'empty-icon', 'aria-hidden': 'true', text: '…' }),
        el('h2', { class: 'empty-title', id: 'empty-title', text: '该场模考仍在进行中' }),
        el('p', { class: 'empty-sub', text: '交卷后才能查看成绩与逐题回顾。' }),
        el('div', { class: 'summary-actions' },
          btn('继续作答', 'btn-primary', { action: 'exam-continue' }),
          btn('返回模考首页', 'btn-secondary', { action: 'goto', path: '/exam' })
        )
      ));
      return;
    }
    view.replaceChildren(buildExamResultContent());
  }

  function setExamResultFilter(filter) {
    if (filter !== 'wrong' && filter !== 'all' && filter !== 'correct') return;
    if (!EXAM_RESULT_RE.test(state.route || '')) return;
    if (state.examResult.phase !== 'ready') return;
    if (state.examResult.filter === filter) return;
    state.examResult.filter = filter;
    renderExamResultView();
    var labels = { wrong: '错题（含未答）', all: '全部', correct: '正确' };
    announce('已筛选：' + labels[filter]);
  }

  /* ---------------- 错题本 2.0 操作 ---------------- */

  function setWrongTab(tab) {
    if (tab !== 'exam' && tab !== 'practice' && tab !== 'mastered') return;
    state.wrongTab = tab;
    state.wrongBook.actionError = null;
    state.wrongBook.startError = null;
    if (state.route === '/wrong') renderWrongView();
    announce(tab === 'exam' ? '考试错题' : (tab === 'practice' ? '练习错题' : '已掌握'));
  }

  function setWrongScope(scope) {
    if (scope !== 'all' && scope !== 'exam' && scope !== 'practice') return;
    state.wrongScope = scope;
    state.wrongBook.startError = null;
    if (state.route === '/wrong') renderWrongView();
  }

  function setWrongLimit(limit) {
    if (REDO_LIMIT_OPTIONS.indexOf(limit) === -1) return;
    state.wrongLimit = limit;
    state.wrongBook.startError = null;
    if (state.route === '/wrong') renderWrongView();
  }

  function startSmartRedo() {
    var wb = state.wrongBook;
    if (wb.startingRedo) return;
    wb.startingRedo = true;
    wb.startError = null;
    if (state.route === '/wrong') renderWrongView();
    api('/api/wrong-book/redo-queue', {
      method: 'POST',
      body: { scope: state.wrongScope, limit: state.wrongLimit }
    }).then(function (resp) {
      wb.startingRedo = false;
      if (state.route !== '/wrong') return;
      state.redoPrefetch = resp;
      navigate('/wrong/redo');
    }).catch(function (err) {
      wb.startingRedo = false;
      if (err && err.unauthorized) { handleUnauthorized(); return; }
      wb.startError = (err && err.message) ? err.message : '创建重刷队列失败，请稍后重试';
      if (state.route === '/wrong') renderWrongView();
      announce(wb.startError);
    });
  }

  function redoOneWrong(qid) {
    var wb = state.wrongBook;
    if (!qid || wb.busy[qid]) return;
    wb.busy[qid] = 'redo';
    wb.actionError = null;
    wb.startError = null;
    if (state.route === '/wrong') renderWrongView();
    api('/api/wrong-book/redo-queue', {
      method: 'POST',
      body: { scope: 'all', limit: state.wrongLimit, first_qid: qid }
    }).then(function (resp) {
      delete wb.busy[qid];
      if (state.route !== '/wrong') return;
      state.redoPrefetch = resp;
      navigate('/wrong/redo');
    }).catch(function (err) {
      delete wb.busy[qid];
      if (err && err.unauthorized) { handleUnauthorized(); return; }
      wb.actionError = (err && err.message) ? ('无法重刷此题：' + err.message) : '无法重刷此题，请稍后重试';
      if (state.route === '/wrong') {
        renderWrongView();
        if (err && err.status === 400) reloadWrongBook();
      }
      announce(wb.actionError);
    });
  }

  function toggleWrongMastery(qid, action) {
    var wb = state.wrongBook;
    if (!qid || wb.busy[qid]) return;
    wb.busy[qid] = action;
    wb.actionError = null;
    if (state.route === '/wrong') renderWrongView();
    var path = action === 'master' ? '/api/wrong-book/master' : '/api/wrong-book/unmaster';
    api(path, { method: 'POST', body: { qid: qid } }).then(function (resp) {
      delete wb.busy[qid];
      if (resp && resp.counts) applyWrongCounts(resp.counts);
      announce(action === 'master' ? '已标记为已掌握' : '已移回重练');
      if (state.route === '/wrong') reloadWrongBook();
    }).catch(function (err) {
      delete wb.busy[qid];
      if (err && err.unauthorized) { handleUnauthorized(); return; }
      wb.actionError = (action === 'master' ? '标记已掌握失败：' : '移回重练失败：') + ((err && err.message) ? err.message : '请稍后重试');
      if (state.route === '/wrong') renderWrongView();
      announce(wb.actionError);
    });
  }

  function restartRedo() {
    if (state.route !== '/wrong/redo') return;
    var seq = ++state.navSeq;
    var scope = state.redo ? state.redo.scope : state.wrongScope;
    var limit = state.redo ? state.redo.limit : state.wrongLimit;
    state.redoSummary = false;
    state.redoSummaryCounts = null;
    state.redo = null;
    state.redoPhase = 'loading';
    state.q = null;
    renderRedoView();
    api('/api/wrong-book/redo-queue', {
      method: 'POST',
      body: { scope: scope, limit: limit }
    }).then(function (resp) {
      if (seq !== state.navSeq || state.route !== '/wrong/redo') return;
      applyRedoRoundResp(resp, seq);
    }).catch(function (err) {
      if (seq !== state.navSeq || state.route !== '/wrong/redo') return;
      if (err && err.unauthorized) { handleUnauthorized(); return; }
      state.redoPhase = 'error';
      state.redoError = (err && err.message) ? err.message : '';
      renderRedoView();
    });
  }

  /* ---------------- 确认弹窗（通用） ---------------- */

  function initConfirmDialog() {
    var dlg = document.getElementById('confirm-dialog');
    if (!dlg) return;
    var cancelBtn = document.getElementById('confirm-cancel-btn');
    var okBtn = document.getElementById('confirm-ok-btn');
    var errEl = document.getElementById('confirm-error');

    function setBusy(on, busyText) {
      confirmCfg.busy = on;
      if (okBtn) {
        okBtn.disabled = on;
        if (on) okBtn.textContent = busyText || '处理中…';
      }
      if (cancelBtn) cancelBtn.disabled = on;
    }

    if (cancelBtn) {
      cancelBtn.addEventListener('click', function () {
        if (confirmCfg.busy) return;
        closeDialog(dlg);
      });
    }
    if (okBtn) {
      okBtn.addEventListener('click', function () {
        if (confirmCfg.busy) return;
        if (errEl) { errEl.hidden = true; errEl.textContent = ''; }
        var onOk = confirmCfg.onOk;
        var result;
        if (typeof onOk === 'function') {
          try {
            result = onOk({
              setBusy: setBusy,
              setError: function (msg) {
                if (!errEl) return;
                errEl.textContent = msg || '';
                errEl.hidden = !msg;
              },
              close: function () { closeDialog(dlg); }
            });
          } catch (e) {
            result = Promise.reject(e);
          }
        } else {
          result = true;
        }
        if (result && typeof result.then === 'function') {
          setBusy(true, confirmCfg.busyText || '处理中…');
          result.then(function (ok) {
            setBusy(false);
            if (okBtn) okBtn.textContent = confirmCfg.okText || '确定';
            if (ok === false) return;
            closeDialog(dlg);
          }, function (err) {
            setBusy(false);
            if (okBtn) okBtn.textContent = confirmCfg.okText || '确定';
            if (err && err.unauthorized) return;
            var msg = '操作失败，请稍后重试';
            if (err && err.message === 'save-failed') msg = '有答案尚未保存成功，请检查网络后重试';
            else if (err && err.message === 'submit-failed') msg = '交卷失败，请检查网络后重试';
            else if (err && err.message === 'logout-failed') msg = '退出失败，请稍后重试';
            else if (err && err.userMessage) msg = err.userMessage;
            if (errEl) {
              errEl.textContent = msg;
              errEl.hidden = false;
            }
          });
        } else if (result !== false) {
          closeDialog(dlg);
        }
      });
    }
    dlg.addEventListener('click', function (ev) {
      if (ev.target !== dlg) return;
      if (confirmCfg.busy) return;
      closeDialog(dlg);
    });
    dlg.addEventListener('cancel', function (ev) {
      // 请求进行中时禁止 Esc 关闭弹窗
      if (confirmCfg.busy) ev.preventDefault();
    });
  }

  function openConfirm(opts) {
    var dlg = document.getElementById('confirm-dialog');
    if (!dlg) return;
    opts = opts || {};
    var titleEl = document.getElementById('confirm-title');
    var descEl = document.getElementById('confirm-desc');
    var errEl = document.getElementById('confirm-error');
    var okBtn = document.getElementById('confirm-ok-btn');
    var cancelBtn = document.getElementById('confirm-cancel-btn');
    if (titleEl) titleEl.textContent = opts.title || '请确认';
    if (descEl) descEl.textContent = opts.desc || '';
    if (errEl) { errEl.hidden = true; errEl.textContent = ''; }
    if (okBtn) {
      okBtn.disabled = false;
      okBtn.textContent = opts.okText || '确定';
      okBtn.className = 'btn ' + (opts.okClass || 'btn-primary');
    }
    if (cancelBtn) {
      cancelBtn.disabled = false;
      cancelBtn.textContent = opts.cancelText || '取消';
      cancelBtn.className = 'btn btn-secondary';
    }
    confirmCfg = {
      onOk: opts.onOk || null,
      busy: false,
      okText: opts.okText || '确定',
      busyText: opts.busyText || '处理中…'
    };
    openDialog(dlg);
    if (cancelBtn) { try { cancelBtn.focus(); } catch (e) { /* ignore */ } }
  }

  function openConfirmDialog() {
    openConfirm({
      title: '退出登录？',
      desc: '退出后需要重新输入口令才能继续刷题，作答进度与错题本仍保存在服务端。',
      okText: '退出登录',
      okClass: 'btn-danger',
      cancelText: '取消',
      busyText: '正在退出…',
      onOk: function () {
        return api('/api/logout', { method: 'POST', body: {} }).then(function () {
          window.location.replace('/login');
          return true;
        }, function (err) {
          if (err && err.unauthorized) {
            window.location.replace('/login');
            return true;
          }
          throw new Error('logout-failed');
        });
      }
    });
  }

  /* ---------------- 全局事件 ---------------- */

  function handleAction(action, target) {
    switch (action) {
      case 'logout': openConfirmDialog(); break;
      case 'open-jump': openJumpDialog(); break;
      case 'dismiss-tip': dismissTip(); break;
      case 'retry-boot': bootApp(); break;
      case 'retry-question': retryQuestion(); break;
      case 'retry-wrong': enterWrong(); break;
      case 'retry-redo':
        if (state.redo && state.redo.ids && state.redo.ids.length && state.q && state.q.qid) retryQuestion();
        else enterRedo();
        break;
      case 'goto': navigate((target && target.dataset && target.dataset.path) || '/'); break;
      case 'prev': seqStep(-1); break;
      case 'next': seqStep(1); break;
      case 'submit': submitCurrent(); break;
      case 'again': againCurrent(); break;
      case 'finish-seq': finishSequential(); break;
      case 'finish-redo': finishRedo(); break;
      case 'go-first': goFirst(); break;
      case 'redo-prev': redoStep(-1); break;
      case 'redo-next': redoStep(1); break;
      case 'redo-restart': restartRedo(); break;
      case 'start-redo': startSmartRedo(); break;

      /* 模考首页 */
      case 'retry-exam-home': enterExamHome(); break;
      case 'start-exam': startExam(); break;
      case 'exam-chapters-all': setAllExamChapters(true); break;
      case 'exam-chapters-none': setAllExamChapters(false); break;
      case 'exam-quick-time': setExamQuick('duration', target.dataset.value); break;
      case 'exam-quick-single': setExamQuick('singleCount', target.dataset.value); break;
      case 'exam-quick-multi': setExamQuick('multiCount', target.dataset.value); break;
      case 'exam-continue': navigate('/exam/take'); break;
      case 'exam-abandon-open': openExamAbandonConfirm(target.dataset.id || (state.examHome.active && state.examHome.active.id)); break;

      /* 模考作答 */
      case 'retry-exam-take': enterExamTake(); break;
      case 'exam-panel-toggle': examTogglePanel(); break;
      case 'exam-goto': examSwitchTo(Number(target.dataset.index), { closePanel: true }); break;
      case 'exam-prev': examSwitchTo((state.examTake ? state.examTake.idx : 0) - 1); break;
      case 'exam-next': examSwitchTo((state.examTake ? state.examTake.idx : 0) + 1); break;
      case 'exam-clear': examClearCurrent(); break;
      case 'exam-retry-save': retryExamSave(); break;
      case 'exam-leave': examLeave(); break;
      case 'exam-submit-open': openExamSubmitConfirm(); break;
      case 'exam-submit-retry': retryExamSubmit(); break;

      /* 模考成绩页 */
      case 'retry-exam-result': enterExamResult(state.route); break;
      case 'exam-result-filter': setExamResultFilter(target.dataset.filter); break;
      case 'exam-view-wrong':
        state.wrongTab = 'exam';
        state.wrongBook.actionError = null;
        navigate('/wrong');
        break;
      case 'exam-again':
        state.examScrollSetup = true;
        navigate('/exam');
        break;

      /* 错题本 2.0 */
      case 'wrong-tab': setWrongTab(target.dataset.tab); break;
      case 'wrong-tab-goto': setWrongTab(target.dataset.tab); break;
      case 'wrong-scope': setWrongScope(target.dataset.scope); break;
      case 'wrong-limit': setWrongLimit(Number(target.dataset.limit)); break;
      case 'start-smart-redo': startSmartRedo(); break;
      case 'wrong-redo-one': redoOneWrong(target.dataset.qid); break;
      case 'wrong-master': toggleWrongMastery(target.dataset.qid, 'master'); break;
      case 'wrong-unmaster': toggleWrongMastery(target.dataset.qid, 'unmaster'); break;
      case 'goto-mastered': state.wrongTab = 'mastered'; navigate('/wrong'); break;
      default: break;
    }
  }

  function onDocumentClick(ev) {
    if (ev.defaultPrevented) return;
    if (ev.button !== undefined && ev.button !== 0) return;
    var t = ev.target;
    if (!t || !t.closest) return;

    var link = t.closest('a[data-link]');
    if (link) {
      if (ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) return;
      ev.preventDefault();
      navigate(link.getAttribute('href'));
      return;
    }

    var examOpt = t.closest('[data-exam-opt]');
    if (examOpt) {
      if (examOpt.disabled) return;
      examToggleOption(examOpt.dataset.examOpt);
      return;
    }

    var optBtn = t.closest('[data-opt]');
    if (optBtn) {
      if (optBtn.closest('#jump-dialog')) return;
      toggleOption(optBtn.dataset.opt);
      return;
    }

    var actEl = t.closest('[data-action]');
    if (actEl) {
      if (actEl.disabled) return;
      handleAction(actEl.dataset.action, actEl);
    }
  }

  function onDocumentKeydown(ev) {
    if (ev.defaultPrevented || ev.ctrlKey || ev.metaKey || ev.altKey) return;
    if (document.querySelector('dialog[open]')) return;
    var t = ev.target;
    if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.tagName === 'SELECT' || t.isContentEditable)) return;
    if (state.route === '/exam/take') {
      onExamKeydown(ev);
      return;
    }
    var q = state.q;
    if (!q || q.phase !== 'ready' || q.locked || q.submitting) return;
    if (state.summary || state.redoSummary) return;
    if (state.route !== '/' && state.route !== '/wrong/redo') return;

    var k = (ev.key || '').toLowerCase();
    var key = null;
    if (k.length === 1 && k >= 'a' && k <= 'e') key = k.toUpperCase();
    else if (k.length === 1 && k >= '1' && k <= '5') key = String.fromCharCode(65 + (Number(k) - 1));

    if (key) {
      var exists = false;
      var options = q.question.options || [];
      for (var i = 0; i < options.length; i++) {
        if (options[i].key === key) { exists = true; break; }
      }
      if (!exists) return;
      ev.preventDefault();
      toggleOption(key);
      return;
    }
    if (ev.key === 'Enter') {
      if (t && t.closest && t.closest('button, a, input, select, textarea')) return;
      if (q.selected.size > 0) {
        ev.preventDefault();
        submitCurrent();
      }
    }
  }

  function onVisibilityChange() {
    if (document.visibilityState === 'hidden') return;
    if (state.route === '/exam/take' && state.examTake && state.examTake.tickNow) {
      try { state.examTake.tickNow(); } catch (e) { /* ignore */ }
    }
    if (state.route === '/exam' && state.examHome.tickNow) {
      try { state.examHome.tickNow(); } catch (e2) { /* ignore */ }
    }
  }

  function onPopstate() {
    var canonical = canonicalPath(window.location.pathname);
    if (!canonical) {
      history.replaceState({}, '', '/');
      canonical = '/';
    } else if (canonical !== window.location.pathname) {
      history.replaceState({}, '', canonical);
    }
    handleRouteChange(canonical);
  }

  function init() {
    state.route = resolveInitialRoute();
    document.title = routeTitle(state.route);
    initJumpDialog();
    initConfirmDialog();
    document.addEventListener('click', onDocumentClick);
    document.addEventListener('keydown', onDocumentKeydown);
    document.addEventListener('visibilitychange', onVisibilityChange);
    window.addEventListener('popstate', onPopstate);
    bootApp();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
