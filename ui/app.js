(function () {
  'use strict';

  function qs(id) {
    return document.getElementById(id);
  }

  function clamp(v, lo, hi) {
    return Math.min(hi, Math.max(lo, Number(v) || 0));
  }

  function escapeHtml(str) {
    return String(str || '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function formatTime(d) {
    return (d || new Date()).toTimeString().slice(0, 8);
  }

  function formatShortTime(d) {
    return (d || new Date()).toTimeString().slice(0, 5);
  }

  function formatBytes(bytes) {
    var b = Number(bytes || 0);
    if (!b) return '0 B';
    if (b < 1024) return b + ' B';
    if (b < 1024 * 1024) return (b / 1024).toFixed(1) + ' KB';
    return (b / (1024 * 1024)).toFixed(2) + ' MB';
  }

  function createSvgEl(size, viewBox, paths, strokeWidth) {
    var ns = 'http://www.w3.org/2000/svg';
    var svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('width', String(size));
    svg.setAttribute('height', String(size));
    svg.setAttribute('viewBox', viewBox || '0 0 24 24');
    svg.setAttribute('fill', 'none');
    svg.setAttribute('stroke', 'currentColor');
    svg.setAttribute('stroke-width', String(strokeWidth || 1.9));
    svg.setAttribute('stroke-linecap', 'round');
    svg.setAttribute('stroke-linejoin', 'round');
    paths.forEach(function (d) {
      var p = document.createElementNS(ns, 'path');
      p.setAttribute('d', d);
      svg.appendChild(p);
    });
    return svg;
  }

  // ── Non-Blocking Toast ───────────────────────────────────────
  var _toastTimer = null;
  function showToast(msg) {
    var box = qs('toastBox');
    var txt = qs('toastText');
    if (!box || !txt) return;
    txt.textContent = String(msg || '');
    box.classList.add('visible');
    if (_toastTimer) clearTimeout(_toastTimer);
    _toastTimer = setTimeout(function () {
      box.classList.remove('visible');
    }, 2000);
  }

  // ── Ephemeral Session Auth & API Fetch ───────────────────────
  var _hudSessionToken = '';
  var _tokenPromise = null;

  function _hasPywebviewTokenBridge() {
    return Boolean(
      window.pywebview &&
      window.pywebview.api &&
      typeof window.pywebview.api.get_session_token === 'function'
    );
  }

  function resolveSessionToken() {
    if (_hudSessionToken) return Promise.resolve(_hudSessionToken);
    if (_hasPywebviewTokenBridge()) {
      if (!_tokenPromise) {
        _tokenPromise = Promise.resolve(window.pywebview.api.get_session_token())
          .then(function (tok) {
            _hudSessionToken = String(tok || '').trim();
            _tokenPromise = null;
            return _hudSessionToken;
          })
          .catch(function () {
            _tokenPromise = null;
            return _hudSessionToken;
          });
      }
      return _tokenPromise;
    }
    if (!_tokenPromise) {
      _tokenPromise = new Promise(function (resolve) {
        var settled = false;
        var pollTimer = null;
        var maxTimer = null;
        function finish() {
          if (settled) return;
          settled = true;
          if (pollTimer) clearInterval(pollTimer);
          if (maxTimer) clearTimeout(maxTimer);
          window.removeEventListener('pywebviewready', onReady);
          _tokenPromise = null;
          if (_hasPywebviewTokenBridge()) {
            Promise.resolve(window.pywebview.api.get_session_token())
              .then(function (tok) {
                _hudSessionToken = String(tok || '').trim();
                resolve(_hudSessionToken);
              })
              .catch(function () { resolve(_hudSessionToken); });
          } else {
            resolve(_hudSessionToken);
          }
        }
        function onReady() { finish(); }
        window.addEventListener('pywebviewready', onReady, { once: true });
        pollTimer = setInterval(function () {
          if (_hasPywebviewTokenBridge()) finish();
        }, 50);
        maxTimer = setTimeout(finish, 15000);
      });
    }
    return _tokenPromise;
  }

  function formatApiError(data, status, fallback) {
    var raw = '';
    if (data && typeof data === 'object') {
      if (data.error) raw = String(data.error);
      else if (data.detail) {
        raw = typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail);
      }
    }
    var msg = raw || fallback || 'Command failed.';
    if (typeof status === 'number' && (status < 200 || status >= 300)) {
      return 'HTTP ' + status + ': ' + msg;
    }
    return msg;
  }

  function parseJsonSafe(rawText) {
    if (!rawText) return null;
    try {
      return JSON.parse(rawText);
    } catch (e) {
      return null;
    }
  }

  function apiFetch(url, opts) {
    return resolveSessionToken().then(function (tok) {
      var nextOpts = Object.assign({}, opts || {});
      var hdrs = Object.assign({}, (opts && opts.headers) || {});
      if (tok) {
        hdrs['X-Jarvis-Session-Token'] = tok;
      }
      nextOpts.headers = hdrs;
      return fetch(url, nextOpts).then(function (resp) {
        if (resp && !resp.ok && typeof addLogLine === 'function') {
          if (typeof resp.clone === 'function') {
            return resp.clone().text()
              .then(function (bodyText) {
                var parsed = parseJsonSafe(bodyText);
                addLogLine('HTTP', url + ' -> ' + formatApiError(parsed, resp.status, resp.statusText || 'Request failed.'));
                return resp;
              })
              .catch(function () {
                addLogLine('HTTP', url + ' -> HTTP ' + resp.status);
                return resp;
              });
          }
          addLogLine('HTTP', url + ' -> HTTP ' + resp.status);
        }
        return resp;
      });
    });
  }

  // ── Safe Markdown Renderer ───────────────────────────────────
  var _codeStore = [];

  function renderInlineMd(raw) {
    var s = escapeHtml(raw);
    var codes = [];
    s = s.replace(/`([^`]+)`/g, function (_, code) {
      codes.push('<code>' + code + '</code>');
      return '\u0000ICODE' + (codes.length - 1) + '\u0000';
    });
    s = s.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, function (_, label, url) {
      var cleanUrl = String(url || '').trim();
      if (!/^https?:\/\/[^\s"'<>()]+$/i.test(cleanUrl)) {
        return label;
      }
      return '<a href="' + cleanUrl + '" target="_blank" rel="noopener noreferrer">' + label + '</a>';
    });
    s = s.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
    s = s.replace(/(^|[^*])\*([^*\n]+)\*/g, '$1<em>$2</em>');
    s = s.replace(/\u0000ICODE(\d+)\u0000/g, function (_, i) {
      return codes[Number(i)] || '';
    });
    return s;
  }

  function renderMarkdown(raw) {
    var text = String(raw || '').replace(/\r\n/g, '\n');
    var blocks = [];
    text = text.replace(/```([a-zA-Z0-9_-]*)\n([\s\S]*?)```/g, function (_, lang, code) {
      var id = _codeStore.length;
      var trimmed = code.replace(/\n$/, '');
      _codeStore.push(trimmed);
      var langLabel = lang ? escapeHtml(lang) : 'text';
      blocks.push(
        '<div class="code-block">' +
          '<div class="code-head"><span>' + langLabel + '</span>' +
          '<button class="copy-btn" type="button" data-copy-id="' + id + '">Copy</button></div>' +
          '<pre><code>' + escapeHtml(trimmed) + '</code></pre>' +
        '</div>'
      );
      return '\n\u0000CBLOCK' + (blocks.length - 1) + '\u0000\n';
    });

    var lines = text.split('\n');
    var out = [];
    var inUl = false;
    var inOl = false;

    function closeLists() {
      if (inUl) { out.push('</ul>'); inUl = false; }
      if (inOl) { out.push('</ol>'); inOl = false; }
    }

    for (var i = 0; i < lines.length; i++) {
      var line = lines[i];
      var cbMatch = line.match(/^\u0000CBLOCK(\d+)\u0000$/);
      if (cbMatch) {
        closeLists();
        out.push(blocks[Number(cbMatch[1])] || '');
        continue;
      }

      var hMatch = line.match(/^(#{1,3})\s+(.*)$/);
      if (hMatch) {
        closeLists();
        var lvl = hMatch[1].length;
        out.push('<h' + lvl + '>' + renderInlineMd(hMatch[2]) + '</h' + lvl + '>');
        continue;
      }

      var bqMatch = line.match(/^>\s?(.*)$/);
      if (bqMatch) {
        closeLists();
        out.push('<blockquote>' + renderInlineMd(bqMatch[1]) + '</blockquote>');
        continue;
      }

      var ulMatch = line.match(/^\s*(?:[-*]|•)\s+(.*)$/);
      if (ulMatch) {
        if (inOl) { out.push('</ol>'); inOl = false; }
        if (!inUl) { out.push('<ul>'); inUl = true; }
        out.push('<li>' + renderInlineMd(ulMatch[1]) + '</li>');
        continue;
      }

      var olMatch = line.match(/^\s*\d+\.\s+(.*)$/);
      if (olMatch) {
        if (inUl) { out.push('</ul>'); inUl = false; }
        if (!inOl) { out.push('<ol>'); inOl = true; }
        out.push('<li>' + renderInlineMd(olMatch[1]) + '</li>');
        continue;
      }

      closeLists();
      if (line.trim() === '') {
        continue;
      }
      out.push('<p>' + renderInlineMd(line) + '</p>');
    }
    closeLists();

    return out.join('');
  }

  function copyToClipboard(text, btn) {
    function markCopied() {
      if (btn) {
        var orig = btn.textContent;
        btn.textContent = 'Copied';
        setTimeout(function () { btn.textContent = orig; }, 1200);
      } else {
        showToast('Copied');
      }
    }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(markCopied).catch(function () {
        fallbackCopy(text);
        markCopied();
      });
    } else {
      fallbackCopy(text);
      markCopied();
    }
  }

  function fallbackCopy(text) {
    var ta = document.createElement('textarea');
    ta.value = text;
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.select();
    try { document.execCommand('copy'); } catch (e) {}
    document.body.removeChild(ta);
  }

  document.addEventListener('click', function (ev) {
    var btn = ev.target && ev.target.closest ? ev.target.closest('.copy-btn') : null;
    if (btn && btn.dataset.copyId != null) {
      var code = _codeStore[Number(btn.dataset.copyId)] || '';
      copyToClipboard(code, btn);
    }
  });

  // ── Theme, Accent & Pill Position Engine ─────────────────────
  var systemDarkQuery = window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null;
  var themeMode = 'auto';        // 'auto' | 'light' | 'dark'
  var resolvedTheme = 'dark';    // 'light' | 'dark'
  var accentColor = 'mono';      // 'mono' | 'terracotta' | 'slate' | 'sage'
  var pillPosition = 'top-center'; // 'top-center' | 'bottom-center'
  var _registryThemeCache = null;

  var THEME_ICON_PATHS = {
    auto: ['M9 17.25v1.007a3 3 0 01-.879 2.122L7.5 21h9l-.621-.621A3 3 0 0115 18.257V17.25m6-12V15a2.25 2.25 0 01-2.25 2.25H5.25A2.25 2.25 0 013 15V5.25m18 0A2.25 2.25 0 0018.75 3H5.25A2.25 2.25 0 003 5.25m18 0V12a2.25 2.25 0 01-2.25 2.25H5.25A2.25 2.25 0 013 12V5.25'],
    light: ['M12 3v2.25m6.364.386l-1.591 1.591M21 12h-2.25m-.386 6.364l-1.591-1.591M12 18.75V21m-4.773-4.227l-1.591 1.591M5.25 12H3m4.227-4.773L5.636 5.636M15.75 12a3.75 3.75 0 11-7.5 0 3.75 3.75 0 017.5 0z'],
    dark: ['M21.752 15.002A9.718 9.718 0 0118 15.75c-5.385 0-9.75-4.365-9.75-9.75 0-1.33.266-2.597.748-3.752A9.753 9.753 0 003 11.25C3 16.635 7.365 21 12.75 21a9.753 9.753 0 009.002-5.998z']
  };

  function resolveAutoTheme() {
    if (_registryThemeCache === 'light' || _registryThemeCache === 'dark') {
      return _registryThemeCache;
    }
    if (systemDarkQuery && typeof systemDarkQuery.matches === 'boolean') {
      return systemDarkQuery.matches ? 'dark' : 'light';
    }
    return 'dark';
  }

  function refreshRegistrySystemTheme() {
    if (window.pywebview && window.pywebview.api && typeof window.pywebview.api.get_system_theme === 'function') {
      return Promise.resolve(window.pywebview.api.get_system_theme())
        .then(function (t) {
          var norm = String(t || '').trim().toLowerCase();
          if (norm === 'light' || norm === 'dark') {
            _registryThemeCache = norm;
            if (themeMode === 'auto') applyTheme(themeMode, false);
          }
          return _registryThemeCache;
        })
        .catch(function () { return null; });
    }
    return Promise.resolve(null);
  }

  function syncNativeThemeChrome(pref) {
    if (window.pywebview && window.pywebview.api && typeof window.pywebview.api.apply_theme_chrome === 'function') {
      Promise.resolve(window.pywebview.api.apply_theme_chrome(pref)).catch(function () {});
    }
  }

  function applyTheme(pref, persist) {
    var norm = String(pref || 'auto').trim().toLowerCase();
    if (norm !== 'light' && norm !== 'dark') norm = 'auto';
    themeMode = norm;
    resolvedTheme = norm === 'auto' ? resolveAutoTheme() : norm;

    document.documentElement.classList.toggle('dark', resolvedTheme === 'dark');
    document.documentElement.setAttribute('data-theme', resolvedTheme);

    var sel = qs('setThemeMode');
    if (sel) sel.value = norm;

    var desc = qs('setThemeDesc');
    if (desc) {
      desc.textContent = norm === 'auto'
        ? ('Matching Windows theme (currently ' + (resolvedTheme === 'dark' ? 'Warm Obsidian Dark' : 'Warm Off-White Light') + ').')
        : ('Locked to ' + (norm === 'dark' ? 'Warm Obsidian Dark' : 'Warm Off-White Light') + ' mode.');
    }

    document.querySelectorAll('[data-theme-pick]').forEach(function (btn) {
      btn.classList.toggle('active', btn.dataset.themePick === norm);
    });

    var iconWrap = qs('sidebarThemeIcon');
    if (iconWrap) {
      iconWrap.replaceChildren(createSvgEl(13, '0 0 24 24', THEME_ICON_PATHS[norm] || THEME_ICON_PATHS.auto, 1.8));
    }
    var txtEl = qs('sidebarThemeText');
    if (txtEl) {
      txtEl.textContent = norm === 'auto' ? 'Auto' : (norm === 'light' ? 'Light' : 'Dark');
    }

    syncNativeThemeChrome(norm);

    if (persist) {
      persistAppearancePatch({ theme_mode: norm });
    }
  }

  function cycleTheme() {
    var order = ['auto', 'light', 'dark'];
    var next = order[(order.indexOf(themeMode) + 1) % order.length];
    applyTheme(next, true);
    showToast(next === 'auto' ? ('Theme: Auto (' + resolvedTheme + ')') : ('Theme: ' + next.charAt(0).toUpperCase() + next.slice(1)));
  }

  function applyAccent(name, persist) {
    var norm = String(name || 'mono').trim().toLowerCase();
    if (['mono', 'terracotta', 'slate', 'sage'].indexOf(norm) === -1) norm = 'mono';
    accentColor = norm;
    document.documentElement.setAttribute('data-accent', norm);

    document.querySelectorAll('[data-accent-pick]').forEach(function (btn) {
      btn.classList.toggle('active', btn.dataset.accentPick === norm);
    });

    if (persist) {
      persistAppearancePatch({ accent_color: norm });
    }
  }

  function applyPillPosition(pos, persist) {
    var raw = String(pos || 'top-center').trim().toLowerCase().replace('_', '-');
    var norm = (raw === 'bottom' || raw === 'bottom-center') ? 'bottom-center' : 'top-center';
    pillPosition = norm;

    document.querySelectorAll('[data-pill-pos-pick]').forEach(function (btn) {
      btn.classList.toggle('active', btn.dataset.pillPosPick === norm);
    });

    if (persist) {
      persistAppearancePatch({ pill_position: norm }).then(function () {
        if (window.pywebview && window.pywebview.api && typeof window.pywebview.api.recenter_pill === 'function') {
          window.pywebview.api.recenter_pill().catch(function () {});
        }
      });
    }
  }

  function persistAppearancePatch(patch) {
    return apiFetch('/api/settings', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(patch)
    }).catch(function () {});
  }

  if (systemDarkQuery && typeof systemDarkQuery.addEventListener === 'function') {
    systemDarkQuery.addEventListener('change', function (ev) {
      _registryThemeCache = ev.matches ? 'dark' : 'light';
      if (themeMode === 'auto') applyTheme('auto', false);
    });
  }
  window.addEventListener('focus', function () {
    if (themeMode === 'auto') refreshRegistrySystemTheme();
  });

  // ── Dual-Mode Hybrid HUD State & Navigation ──────────────────
  var VIEW_TITLES = {
    chat: 'Chat',
    memory: 'Memory & Sync',
    procedures: 'Procedures',
    tasks: 'Tasks',
    settings: 'Settings'
  };
  var hudMode = 'workspace';     // 'pill' | 'drawer' | 'workspace'
  var currentView = 'chat';
  var sidebarCollapsed = false;
  var inspectorOpen = false;
  var _liveCallActive = false;
  var _currentState = 'ASLEEP';
  var _currentMuted = false;
  var currentOfflineMode = false;
  var currentCloudModelMode = 'auto';

  function setHudMode(mode) {
    var target = String(mode || 'workspace').trim().toLowerCase();
    if (['pill', 'drawer', 'workspace'].indexOf(target) === -1) target = 'workspace';
    hudMode = target;

    var root = qs('hudRoot');
    if (root) root.setAttribute('data-hud-mode', target);

    if (window.pywebview && window.pywebview.api && typeof window.pywebview.api.set_hud_mode === 'function') {
      Promise.resolve(window.pywebview.api.set_hud_mode(target)).catch(function () {});
    }

    if (target === 'drawer') {
      renderDrawerBody();
      setTimeout(function () {
        var inp = qs('drawerInput');
        if (inp) inp.focus();
      }, 45);
    } else if (target === 'workspace') {
      renderChatHistoryList();
      if (currentView === 'chat') {
        scrollChatToBottom();
        setTimeout(function () {
          var inp = qs('cmdInput');
          if (inp) inp.focus();
        }, 45);
      }
    }
  }

  function updateShellChrome() {
    var shell = qs('appShell');
    if (shell) shell.classList.toggle('sidebar-collapsed', sidebarCollapsed);
    var inspBtn = qs('sidebarInspectorBtn');
    if (inspBtn) inspBtn.classList.toggle('active', inspectorOpen);
  }

  function switchView(view) {
    if (!VIEW_TITLES[view]) view = 'chat';
    currentView = view;

    Object.keys(VIEW_TITLES).forEach(function (v) {
      var cap = v.charAt(0).toUpperCase() + v.slice(1);
      var sec = qs('view' + cap);
      if (sec) sec.classList.toggle('active', v === view);
    });

    document.querySelectorAll('.nav-item').forEach(function (el) {
      el.classList.toggle('active', el.dataset.view === view);
    });

    if (view === 'procedures') loadProcedures();
    if (view === 'tasks') loadTasksList();
    if (view === 'memory') refreshMemoryWorkspace();
    if (view === 'settings') {
      setInlineMsg('saveMsg', '', '');
      setInlineMsg('keysTestMsg', '', '');
      setInlineMsg('voiceTestMsg', '', '');
      loadSettingsState();
      refreshOllamaModels();
      refreshHardwareMicrophones();
      refreshHardwareCameras();
    }
    if (view === 'chat' && hudMode === 'workspace') {
      setTimeout(function () {
        var inp = qs('cmdInput');
        if (inp) inp.focus();
      }, 20);
    }
  }

  function toggleSidebar(force) {
    sidebarCollapsed = typeof force === 'boolean' ? !force : !sidebarCollapsed;
    updateShellChrome();
  }

  function toggleInspector(force) {
    inspectorOpen = typeof force === 'boolean' ? force : !inspectorOpen;
    var insp = qs('inspector');
    if (insp) insp.classList.toggle('hidden', !inspectorOpen);
    updateShellChrome();
  }

  function toggleFullscreen() {
    if (window.pywebview && window.pywebview.api && typeof window.pywebview.api.toggle_fullscreen === 'function') {
      window.pywebview.api.toggle_fullscreen().catch(function () {});
    }
  }

  // ── Chat State & Editorial Turn Rendering ────────────────────
  var chatThread = qs('chatThread');
  var chatScroll = qs('chatScroll');
  var chatEmpty = qs('chatEmpty');
  var activeTurn = null;
  var pendingEchoQueue = [];
  var MAX_CHAT_NODES = 300;
  var activeChatSessionId = null;
  var cachedChatSessions = [];
  var _chatHistoryLoaded = false;
  var _chatHistoryRetryTimer = null;
  var _lastDrawerCard = null;
  var _inFlightController = null;
  var _isGenerating = false;

  function formatShortChatDate(tsStr) {
    var raw = String(tsStr || '').trim();
    if (!raw) return '';
    var d = new Date(raw.replace(' ', 'T'));
    if (isNaN(d.getTime())) return raw.slice(0, 10);
    var now = new Date();
    var todayKey = now.getFullYear() + '-' + now.getMonth() + '-' + now.getDate();
    var dKey = d.getFullYear() + '-' + d.getMonth() + '-' + d.getDate();
    if (dKey === todayKey) {
      return d.toTimeString().slice(0, 5);
    }
    var yest = new Date(now.getTime() - 86400000);
    var yKey = yest.getFullYear() + '-' + yest.getMonth() + '-' + yest.getDate();
    if (dKey === yKey) return 'Yesterday';
    return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
  }

  function formatMsgTime(tsStr) {
    if (!tsStr) return formatShortTime();
    var raw = String(tsStr).trim();
    if (raw.length >= 19 && raw.charAt(10) === ' ') {
      return raw.slice(11, 16);
    }
    return raw.slice(0, 16);
  }

  function scrollChatToBottom() {
    if (chatScroll) chatScroll.scrollTop = chatScroll.scrollHeight;
  }

  function hideEmptyState() {
    if (chatEmpty && chatEmpty.parentNode) {
      chatEmpty.classList.add('hidden');
    }
  }

  function trimChatNodes() {
    var count = 0;
    for (var i = 0; i < chatThread.children.length; i++) {
      if (chatThread.children[i] !== chatEmpty) count++;
    }
    while (count > MAX_CHAT_NODES) {
      for (var j = 0; j < chatThread.children.length; j++) {
        if (chatThread.children[j] !== chatEmpty) {
          chatThread.removeChild(chatThread.children[j]);
          count--;
          break;
        }
      }
    }
  }

  var MODEL_BADGE_LABELS = {
    'gemini-3.5-flash-lite': '3.5 Flash-Lite',
    'gemini-4-hydrogen': '4 Hydrogen',
    'gemini-4-carbon': '4 Carbon',
    'gemini-4-live': '4 Live'
  };

  function formatModelBadge(modelIdOrLabel) {
    var raw = String(modelIdOrLabel || '').trim();
    if (!raw) return '';
    if (MODEL_BADGE_LABELS[raw]) return MODEL_BADGE_LABELS[raw];
    var low = raw.toLowerCase();
    var keys = Object.keys(MODEL_BADGE_LABELS);
    for (var i = 0; i < keys.length; i++) {
      if (low.indexOf(keys[i]) === 0) return MODEL_BADGE_LABELS[keys[i]];
    }
    return raw;
  }

  function formatDurationShort(totalMs) {
    var ms = Number(totalMs || 0);
    if (ms <= 0) return '';
    if (ms < 1000) return ms + 'ms';
    return (ms / 1000).toFixed(2) + 's';
  }

  function updateStepPillSummary(turn) {
    if (!turn || !turn.stepGroup || !turn.stepList || !turn.stepSummaryText || !turn.stepIconEl) return;
    var names = Object.keys(turn.toolRows);
    if (!names.length) {
      turn.stepGroup.classList.add('hidden');
      return;
    }
    turn.stepGroup.classList.remove('hidden');

    var running = 0;
    var errors = 0;
    var totalMs = 0;
    names.forEach(function (k) {
      var r = turn.toolRows[k];
      if (!r) return;
      if (r.dataset.status === 'running') running++;
      if (r.dataset.status === 'error' || r.dataset.status === 'denied') errors++;
      if (r.dataset.ms) totalMs += Number(r.dataset.ms) || 0;
    });

    var count = names.length;
    var stepWord = count === 1 ? 'step' : 'steps';
    if (running > 0) {
      turn.stepSummaryText.textContent = 'Running ' + count + ' ' + stepWord + '...';
      turn.stepIconEl.className = 'step-pill-icon is-running';
      turn.stepIconEl.replaceChildren(createSvgEl(12, '0 0 24 24', ['M12 6v6l4 2'], 2.2));
    } else if (errors > 0) {
      var errTime = totalMs > 0 ? (' · ' + formatDurationShort(totalMs)) : '';
      turn.stepSummaryText.textContent = 'Ran ' + count + ' ' + stepWord + ' (' + errors + ' issue)' + errTime;
      turn.stepIconEl.className = 'step-pill-icon is-error';
      turn.stepIconEl.replaceChildren(createSvgEl(12, '0 0 24 24', ['M12 9v4m0 4h.01'], 2.2));
    } else {
      var durTxt = totalMs > 0 ? (' · ' + formatDurationShort(totalMs)) : '';
      turn.stepSummaryText.textContent = 'Ran ' + count + ' ' + stepWord + durTxt;
      turn.stepIconEl.className = 'step-pill-icon';
      turn.stepIconEl.replaceChildren(createSvgEl(12, '0 0 24 24', ['M4.5 12.75l6 6 9-13.5'], 2.4));
    }
  }

  function appendUserMessage(text) {
    hideEmptyState();
    activeTurn = null;
    var titleEl = qs('activeChatTitle');
    if (titleEl && (!activeChatSessionId || titleEl.textContent === 'New Chat')) {
      titleEl.textContent = String(text || 'New Chat').slice(0, 48);
    }
    var wrap = document.createElement('div');
    wrap.className = 'msg-user-wrap fade-in';
    var bubble = document.createElement('div');
    bubble.className = 'msg-user';
    bubble.textContent = text;
    wrap.appendChild(bubble);
    chatThread.appendChild(wrap);
    trimChatNodes();
    scrollChatToBottom();
  }

  function ensureAssistantTurn(authorLabel, tsLabel, modelBadge) {
    hideEmptyState();
    var badgeTxt = formatModelBadge(modelBadge);
    if (activeTurn && !activeTurn.finalized) {
      if (authorLabel && activeTurn.authorEl) {
        activeTurn.authorEl.textContent = authorLabel;
      }
      if (badgeTxt && activeTurn.modelBadgeEl) {
        activeTurn.modelBadgeEl.textContent = badgeTxt;
        activeTurn.modelBadgeEl.classList.remove('hidden');
      }
      return activeTurn;
    }

    var root = document.createElement('article');
    root.className = 'msg-assistant fade-in';

    // Collapsible Execution Step Pill (above reply prose)
    var stepGroup = document.createElement('div');
    stepGroup.className = 'step-group hidden';

    var stepPill = document.createElement('button');
    stepPill.type = 'button';
    stepPill.className = 'step-pill';

    var stepIconEl = document.createElement('span');
    stepIconEl.className = 'step-pill-icon';
    stepIconEl.appendChild(createSvgEl(12, '0 0 24 24', ['M4.5 12.75l6 6 9-13.5'], 2.4));

    var stepSummaryText = document.createElement('span');
    stepSummaryText.textContent = 'Ran 0 steps';

    var stepChev = document.createElement('span');
    stepChev.className = 'step-pill-chev';
    stepChev.appendChild(createSvgEl(12, '0 0 24 24', ['M19.5 8.25l-7.5 7.5-7.5-7.5'], 2));

    stepPill.appendChild(stepIconEl);
    stepPill.appendChild(stepSummaryText);
    stepPill.appendChild(stepChev);
    stepPill.addEventListener('click', function () {
      stepGroup.classList.toggle('open');
    });

    var stepList = document.createElement('div');
    stepList.className = 'step-details-panel';
    stepGroup.appendChild(stepPill);
    stepGroup.appendChild(stepList);

    var thinkingEl = document.createElement('div');
    thinkingEl.className = 'msg-thinking hidden';

    var proseEl = document.createElement('div');
    proseEl.className = 'msg-prose hidden';

    // Subtle footer row: accent dot · author · model badge · timestamp
    var footer = document.createElement('div');
    footer.className = 'msg-footer';

    var dot = document.createElement('span');
    dot.className = 'msg-footer-dot';

    var authorEl = document.createElement('span');
    authorEl.className = 'msg-author';
    authorEl.textContent = authorLabel || 'Jarvis';

    var modelBadgeEl = document.createElement('span');
    modelBadgeEl.className = 'msg-model-badge' + (badgeTxt ? '' : ' hidden');
    modelBadgeEl.textContent = badgeTxt;

    var timeEl = document.createElement('span');
    timeEl.textContent = formatMsgTime(tsLabel);

    footer.appendChild(dot);
    footer.appendChild(authorEl);
    footer.appendChild(modelBadgeEl);
    footer.appendChild(timeEl);

    root.appendChild(stepGroup);
    root.appendChild(thinkingEl);
    root.appendChild(proseEl);
    root.appendChild(footer);
    chatThread.appendChild(root);
    trimChatNodes();
    scrollChatToBottom();

    activeTurn = {
      root: root,
      authorEl: authorEl,
      modelBadgeEl: modelBadgeEl,
      timeEl: timeEl,
      stepGroup: stepGroup,
      stepList: stepList,
      stepSummaryText: stepSummaryText,
      stepIconEl: stepIconEl,
      thinkingEl: thinkingEl,
      proseEl: proseEl,
      toolRows: {},
      finalized: false
    };
    return activeTurn;
  }

  function setTurnModelBadge(modelBadge) {
    var badgeTxt = formatModelBadge(modelBadge);
    if (!badgeTxt) return;
    var turn = ensureAssistantTurn('Jarvis', '', badgeTxt);
    if (turn.modelBadgeEl) {
      turn.modelBadgeEl.textContent = badgeTxt;
      turn.modelBadgeEl.classList.remove('hidden');
    }
  }

  function setTurnThinking(label) {
    var turn = ensureAssistantTurn('Jarvis');
    turn.thinkingEl.textContent = label || 'Thinking...';
    turn.thinkingEl.classList.remove('hidden');
    scrollChatToBottom();
  }

  function addOrUpdateToolRow(toolName, status, durationMs) {
    var turn = ensureAssistantTurn();
    var row = turn.toolRows[toolName];
    if (!row || (status === 'running' && row.dataset.done === '1')) {
      row = document.createElement('div');
      row.className = 'step-detail-row';

      var left = document.createElement('span');
      left.className = 'step-detail-left';

      var dot = document.createElement('span');
      dot.className = 'tool-dot';

      var nameEl = document.createElement('span');
      nameEl.className = 'step-detail-name';

      var msEl = document.createElement('span');
      msEl.className = 'step-detail-ms';

      left.appendChild(dot);
      left.appendChild(nameEl);
      row.appendChild(left);
      row.appendChild(msEl);
      turn.stepList.appendChild(row);
      turn.toolRows[toolName] = row;
    }

    var dotEl = row.querySelector('.tool-dot');
    var nameNode = row.querySelector('.step-detail-name');
    var timingEl = row.querySelector('.step-detail-ms');

    nameNode.textContent = toolName;
    row.dataset.status = status;
    dotEl.className = 'tool-dot ' + (status === 'running' ? 'running' : ((status === 'error' || status === 'denied') ? 'error' : 'ok'));

    if (status === 'running') {
      row.dataset.done = '0';
      row.dataset.ms = '0';
      timingEl.textContent = 'running';
    } else {
      row.dataset.done = '1';
      row.dataset.ms = String(durationMs != null ? durationMs : 0);
      timingEl.textContent = status === 'denied'
        ? 'denied'
        : (status === 'error' ? 'failed' : (durationMs != null ? durationMs + 'ms' : 'done'));
    }

    updateStepPillSummary(turn);
    if (_lastDrawerCard && _lastDrawerCard.steps) {
      var found = _lastDrawerCard.steps.filter(function (s) { return s.name === toolName; })[0];
      if (found) {
        found.status = status;
        found.ms = durationMs;
      } else {
        _lastDrawerCard.steps.push({ name: toolName, status: status, ms: durationMs });
      }
      if (hudMode === 'drawer') renderDrawerBody();
    }
    scrollChatToBottom();
  }

  function finalizeAssistantTurn(authorLabel, text, isError, tsLabel, modelBadge) {
    var turn = ensureAssistantTurn(authorLabel, tsLabel, modelBadge);
    var stepsSnapshot = Object.keys(turn.toolRows).map(function (k) {
      var r = turn.toolRows[k];
      return { name: k, status: r.dataset.status || 'ok', ms: Number(r.dataset.ms || 0) || null };
    });

    turn.thinkingEl.classList.add('hidden');
    turn.proseEl.classList.remove('hidden');
    if (isError) {
      var errDiv = document.createElement('div');
      errDiv.className = 'msg-error';
      errDiv.textContent = String(text || '');
      turn.proseEl.replaceChildren(errDiv);
    } else {
      turn.proseEl.innerHTML = renderMarkdown(text);
    }
    if (tsLabel && turn.timeEl) {
      turn.timeEl.textContent = formatMsgTime(tsLabel);
    }
    turn.finalized = true;
    activeTurn = null;
    setGenerating(false);
    scrollChatToBottom();

    _lastDrawerCard = {
      type: isError ? 'error' : 'reply',
      badge: formatModelBadge(modelBadge) || authorLabel || 'Jarvis',
      time: formatMsgTime(tsLabel),
      text: String(text || ''),
      steps: stepsSnapshot
    };
    if (hudMode === 'drawer') {
      renderDrawerBody();
    }
  }

  function clearChatView() {
    while (chatThread.firstChild) {
      chatThread.removeChild(chatThread.firstChild);
    }
    chatThread.appendChild(chatEmpty);
    chatEmpty.classList.remove('hidden');
    var titleEl = qs('activeChatTitle');
    if (titleEl) titleEl.textContent = 'New Chat';
    activeTurn = null;
    pendingEchoQueue = [];
  }

  // ── Persistent Chat History Sidebar ──────────────────────────
  function renderChatHistoryList() {
    var listEl = qs('chatHistoryList');
    if (!listEl) return;
    var badgeEl = qs('chatCountBadge');
    if (badgeEl) badgeEl.textContent = String(cachedChatSessions.length);

    var searchEl = qs('chatHistorySearch');
    var q = (searchEl ? searchEl.value : '').trim().toLowerCase();
    var items = cachedChatSessions.filter(function (s) {
      if (!q) return true;
      return String(s.title || '').toLowerCase().indexOf(q) !== -1;
    });

    listEl.replaceChildren();
    if (!items.length) {
      var empty = document.createElement('div');
      empty.className = 'history-empty';
      empty.textContent = q ? 'No matching chats.' : 'No past chats yet.';
      listEl.appendChild(empty);
      return;
    }

    items.forEach(function (sess) {
      var row = document.createElement('div');
      row.className = 'history-item' + (sess.id === activeChatSessionId ? ' active' : '');
      row.dataset.sessionId = String(sess.id);

      var mainBtn = document.createElement('button');
      mainBtn.type = 'button';
      mainBtn.className = 'history-item-main';
      mainBtn.title = String(sess.title || 'New Chat');

      var titleEl = document.createElement('span');
      titleEl.className = 'history-item-title';
      titleEl.textContent = String(sess.title || 'New Chat');

      var dateEl = document.createElement('span');
      dateEl.className = 'history-item-date';
      dateEl.textContent = formatShortChatDate(sess.updated_at || sess.created_at);

      mainBtn.appendChild(titleEl);
      mainBtn.appendChild(dateEl);
      mainBtn.addEventListener('click', function () {
        selectChatSession(sess.id);
      });

      var delBtn = document.createElement('button');
      delBtn.type = 'button';
      delBtn.className = 'history-del-btn';
      delBtn.title = 'Delete chat';
      delBtn.setAttribute('aria-label', 'Delete chat');
      delBtn.appendChild(createSvgEl(13, '0 0 24 24', ['M3 6h18', 'M19 6l-1 14H6L5 6', 'M10 11v6', 'M14 11v6', 'M9 6V4h6v2'], 1.9));
      delBtn.addEventListener('click', function (ev) {
        ev.stopPropagation();
        deleteChatSessionById(sess.id);
      });

      row.appendChild(mainBtn);
      row.appendChild(delBtn);
      listEl.appendChild(row);
    });
  }

  function startNewChat() {
    clearChatView();
    switchView('chat');
    return apiFetch('/api/chats', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        mode: currentOfflineMode ? 'local' : 'cloud',
        activate: true
      })
    })
      .then(function (r) {
        return r && r.ok ? r.json() : null;
      })
      .then(function (res) {
        if (res && res.ok && res.id) {
          activeChatSessionId = String(res.id);
        } else {
          activeChatSessionId = null;
        }
        renderChatHistoryList();
        loadChatSessions({ autoSelectLatest: false });
      })
      .catch(function () {
        activeChatSessionId = null;
        renderChatHistoryList();
      });
  }

  function selectChatSession(sessionId) {
    var sid = String(sessionId || '').trim();
    if (!sid) return;
    return apiFetch('/api/chats/' + encodeURIComponent(sid))
      .then(function (r) {
        if (!r || !r.ok) {
          throw new Error('HTTP ' + (r ? r.status : 'error'));
        }
        return r.json();
      })
      .then(function (data) {
        if (!data || !data.ok) return;
        activeChatSessionId = String(data.id || sid);
        apiFetch('/api/chats/' + encodeURIComponent(activeChatSessionId) + '/activate', { method: 'POST' })
          .catch(function () {});
        clearChatView();
        var titleEl = qs('activeChatTitle');
        if (titleEl) titleEl.textContent = String(data.title || 'Chat');
        var msgs = Array.isArray(data.messages) ? data.messages : [];
        var author = String(data.mode || '').toLowerCase() === 'local' ? 'Local · Qwen' : 'Jarvis';
        msgs.forEach(function (m) {
          if (m.role === 'user') {
            appendUserMessage(String(m.content || ''));
          } else {
            finalizeAssistantTurn(author, String(m.content || ''), false, m.timestamp || '', m.model_used || '');
          }
        });
        renderChatHistoryList();
        if (currentView !== 'chat') {
          switchView('chat');
        }
      })
      .catch(function () {});
  }

  function deleteChatSessionById(sessionId) {
    var sid = String(sessionId || '').trim();
    if (!sid) return;
    return apiFetch('/api/chats/' + encodeURIComponent(sid), { method: 'DELETE' })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (!res || !res.ok) return;
        cachedChatSessions = cachedChatSessions.filter(function (s) { return s.id !== sid; });
        if (activeChatSessionId === sid) {
          activeChatSessionId = null;
          clearChatView();
          loadChatSessions({ autoSelectLatest: false });
        }
        renderChatHistoryList();
      })
      .catch(function () {});
  }

  function loadChatSessions(opts) {
    var autoSelect = Boolean(opts && opts.autoSelectLatest);
    if (_chatHistoryRetryTimer) {
      clearTimeout(_chatHistoryRetryTimer);
      _chatHistoryRetryTimer = null;
    }
    return apiFetch('/api/chats')
      .then(function (r) {
        if (!r || !r.ok) {
          throw new Error('HTTP ' + (r ? r.status : 'error'));
        }
        return r.json();
      })
      .then(function (data) {
        _chatHistoryLoaded = true;
        cachedChatSessions = (data && Array.isArray(data.sessions)) ? data.sessions : [];
        if (!activeChatSessionId && data && data.active_session_id) {
          activeChatSessionId = String(data.active_session_id);
        }
        renderChatHistoryList();
        if (autoSelect && !activeChatSessionId && cachedChatSessions.length > 0) {
          return selectChatSession(cachedChatSessions[0].id);
        }
      })
      .catch(function () {
        if (!_chatHistoryLoaded && (Date.now() - _startupStartMs) < STARTUP_GRACE_MS) {
          _chatHistoryRetryTimer = setTimeout(function () {
            loadChatSessions({ autoSelectLatest: autoSelect });
          }, 600);
        }
      });
  }

  // ── Quick Drawer Slash Launcher & Output Card ────────────────
  var SLASH_COMMANDS = [
    { cmd: '/task', title: 'Autonomous Task', desc: 'Launch multi-step TaskEngine goal', tag: 'Engine' },
    { cmd: '/voice', title: 'Toggle Live Voice', desc: 'Start or stop full-duplex Gemini 4 Live session', tag: 'Voice' },
    { cmd: '/proc', title: 'Procedures', desc: 'Open saved Tier-0 local workflows', tag: 'Workspace' },
    { cmd: '/memory', title: 'Memory & Sync', desc: 'Inspect local DB and cross-AI sync bridge', tag: 'Workspace' },
    { cmd: '/settings', title: 'Settings', desc: 'Configure theme, accent, API keys & routing', tag: 'Workspace' }
  ];
  var _slashSelectedIdx = 0;

  function runSlashCommand(cmd) {
    var raw = String(cmd || '').trim();
    var norm = raw.toLowerCase().split(' ')[0];
    var inp = qs('drawerInput');
    if (norm === '/task') {
      if (raw.length <= 5) {
        if (inp) {
          inp.value = '/task ';
          inp.focus();
        }
        return true;
      }
      return false;
    }
    if (inp) inp.value = '';
    if (norm === '/voice') {
      action('wake_or_sleep');
      _lastDrawerCard = {
        type: 'reply',
        badge: 'Voice',
        time: formatShortTime(),
        text: _liveCallActive ? 'Ending Live Voice session...' : 'Starting Live Voice session...',
        steps: []
      };
      renderDrawerBody();
      return true;
    }
    if (norm === '/proc' || norm === '/procedures') {
      setHudMode('workspace');
      switchView('procedures');
      return true;
    }
    if (norm === '/memory') {
      setHudMode('workspace');
      switchView('memory');
      return true;
    }
    if (norm === '/settings') {
      setHudMode('workspace');
      switchView('settings');
      return true;
    }
    return false;
  }

  function renderDrawerApprovalCard(container, req) {
    var isHighRisk = String(req.tier || '').toUpperCase() === 'HIGH_RISK';
    var card = document.createElement('div');
    card.className = 'approval-card ' + (isHighRisk ? 'tier-high-risk' : 'tier-confirm') + ' fade-in';

    var head = document.createElement('div');
    head.className = 'approval-head';
    var hLeft = document.createElement('div');
    hLeft.className = 'approval-head-left';
    var badge = document.createElement('span');
    badge.className = 'approval-badge ' + (isHighRisk ? 'high-risk' : 'confirm');
    badge.textContent = isHighRisk ? 'HIGH_RISK' : 'CONFIRM';
    var toolEl = document.createElement('span');
    toolEl.className = 'approval-tool';
    toolEl.textContent = String(req.tool_name || 'unknown');
    hLeft.appendChild(badge);
    hLeft.appendChild(toolEl);

    var hRight = document.createElement('div');
    hRight.className = 'approval-head-right';
    var timerEl = document.createElement('span');
    timerEl.className = 'approval-timer';
    timerEl.id = 'drawerApprovalTimer';
    timerEl.textContent = qs('approvalTimerText') ? qs('approvalTimerText').textContent : '';
    hRight.appendChild(timerEl);

    head.appendChild(hLeft);
    head.appendChild(hRight);

    var qEl = document.createElement('div');
    qEl.className = 'approval-question';
    qEl.textContent = String(req.question || '');

    var argsEl = document.createElement('pre');
    argsEl.className = 'approval-args';
    argsEl.textContent = String(req.raw_args || '{}');

    var track = document.createElement('div');
    track.className = 'approval-countdown-track';
    var fill = document.createElement('div');
    fill.className = 'approval-countdown-fill';
    fill.id = 'drawerApprovalBar';
    track.appendChild(fill);

    var actions = document.createElement('div');
    actions.className = 'approval-actions';
    var denyBtn = document.createElement('button');
    denyBtn.type = 'button';
    denyBtn.className = 'approval-btn-deny';
    denyBtn.textContent = 'Deny';
    denyBtn.addEventListener('click', function () {
      submitApprovalDecision(false, 'user_denied');
    });
    var approveBtn = document.createElement('button');
    approveBtn.type = 'button';
    approveBtn.className = 'approval-btn-approve';
    approveBtn.textContent = 'Approve';
    approveBtn.addEventListener('click', function () {
      submitApprovalDecision(true, 'user_approved');
    });
    actions.appendChild(denyBtn);
    actions.appendChild(approveBtn);

    card.appendChild(head);
    card.appendChild(qEl);
    card.appendChild(argsEl);
    card.appendChild(track);
    card.appendChild(actions);
    container.appendChild(card);
  }

  function renderDrawerBody() {
    var body = qs('drawerBody');
    var inp = qs('drawerInput');
    if (!body) return;
    body.replaceChildren();

    // Active PermissionBroker card takes top priority in Quick Drawer
    if (_activeApproval) {
      renderDrawerApprovalCard(body, _activeApproval);
      return;
    }

    var rawVal = inp ? inp.value.trim() : '';
    var q = rawVal.toLowerCase();
    var showSlash = !rawVal || q.indexOf('/') === 0;
    if (showSlash && (!_lastDrawerCard || q.indexOf('/') === 0)) {
      var filter = q.indexOf('/') === 0 ? q : '';
      var matches = SLASH_COMMANDS.filter(function (c) {
        return !filter || c.cmd.indexOf(filter) !== -1 || c.title.toLowerCase().indexOf(filter.slice(1)) !== -1;
      });
      if (_slashSelectedIdx >= matches.length) _slashSelectedIdx = 0;

      var lbl = document.createElement('div');
      lbl.className = 'drawer-section-label';
      lbl.textContent = 'Quick actions';
      body.appendChild(lbl);

      if (!matches.length) {
        var none = document.createElement('div');
        none.className = 'history-empty';
        none.textContent = 'No matching command.';
        body.appendChild(none);
        return;
      }

      matches.forEach(function (item, idx) {
        var btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'slash-item' + (idx === _slashSelectedIdx ? ' selected' : '');

        var left = document.createElement('div');
        left.className = 'slash-left';

        var cmdPill = document.createElement('span');
        cmdPill.className = 'slash-cmd';
        cmdPill.textContent = item.cmd;

        var meta = document.createElement('div');
        meta.className = 'slash-meta';
        var title = document.createElement('div');
        title.className = 'slash-title';
        title.textContent = item.title;
        var desc = document.createElement('div');
        desc.className = 'slash-desc';
        desc.textContent = item.desc;
        meta.appendChild(title);
        meta.appendChild(desc);

        left.appendChild(cmdPill);
        left.appendChild(meta);

        var tag = document.createElement('span');
        tag.className = 'slash-tag';
        tag.textContent = item.tag;

        btn.appendChild(left);
        btn.appendChild(tag);
        btn.addEventListener('click', function () {
          runSlashCommand(item.cmd);
        });
        body.appendChild(btn);
      });
      return;
    }

    if (_lastDrawerCard) {
      var card = document.createElement('div');
      card.className = 'drawer-card fade-in';

      var head = document.createElement('div');
      head.className = 'drawer-card-head';
      var badge = document.createElement('span');
      badge.className = 'drawer-badge';
      badge.textContent = String(_lastDrawerCard.badge || 'Jarvis');
      var timeEl = document.createElement('span');
      timeEl.className = 'drawer-card-time';
      timeEl.textContent = String(_lastDrawerCard.time || '');
      head.appendChild(badge);
      head.appendChild(timeEl);
      card.appendChild(head);

      if (Array.isArray(_lastDrawerCard.steps) && _lastDrawerCard.steps.length) {
        var stepGrp = document.createElement('div');
        stepGrp.className = 'step-group';
        var sBtn = document.createElement('button');
        sBtn.type = 'button';
        sBtn.className = 'step-pill';
        var sIcon = document.createElement('span');
        sIcon.className = 'step-pill-icon';
        sIcon.appendChild(createSvgEl(11, '0 0 24 24', ['M4.5 12.75l6 6 9-13.5'], 2.4));
        var totMs = 0;
        _lastDrawerCard.steps.forEach(function (st) { totMs += Number(st.ms || 0); });
        var sTxt = document.createElement('span');
        var sw = _lastDrawerCard.steps.length === 1 ? 'step' : 'steps';
        sTxt.textContent = 'Ran ' + _lastDrawerCard.steps.length + ' ' + sw + (totMs ? (' · ' + formatDurationShort(totMs)) : '');
        var sChev = document.createElement('span');
        sChev.className = 'step-pill-chev';
        sChev.appendChild(createSvgEl(11, '0 0 24 24', ['M19.5 8.25l-7.5 7.5-7.5-7.5'], 2));
        sBtn.appendChild(sIcon);
        sBtn.appendChild(sTxt);
        sBtn.appendChild(sChev);
        sBtn.addEventListener('click', function () {
          stepGrp.classList.toggle('open');
        });
        var sPanel = document.createElement('div');
        sPanel.className = 'step-details-panel';
        _lastDrawerCard.steps.forEach(function (st) {
          var row = document.createElement('div');
          row.className = 'step-detail-row';
          var nm = document.createElement('span');
          nm.className = 'step-detail-name';
          nm.textContent = String(st.name || '');
          var ms = document.createElement('span');
          ms.className = 'step-detail-ms';
          ms.textContent = st.ms != null ? (st.ms + 'ms') : String(st.status || 'done');
          row.appendChild(nm);
          row.appendChild(ms);
          sPanel.appendChild(row);
        });
        stepGrp.appendChild(sBtn);
        stepGrp.appendChild(sPanel);
        card.appendChild(stepGrp);
      }

      var content = document.createElement('div');
      if (_lastDrawerCard.type === 'error') {
        content.className = 'msg-error';
        content.textContent = String(_lastDrawerCard.text || '');
      } else {
        content.className = 'msg-prose';
        content.innerHTML = renderMarkdown(_lastDrawerCard.text || '');
      }
      card.appendChild(content);
      body.appendChild(card);
    }
  }

  // ── Inspector Debug Stream ───────────────────────────────────
  var streamEl = qs('stream');
  var STREAM_MAX = 150;

  function addLogLine(src, text, ms) {
    if (!streamEl) return;
    var wrap = document.createElement('div');
    wrap.className = 'stream-line';

    var timeEl = document.createElement('span');
    timeEl.className = 'sl-time';
    timeEl.textContent = formatTime();

    var srcEl = document.createElement('span');
    srcEl.className = 'sl-src';
    srcEl.textContent = src || 'sys';

    var textEl = document.createElement('span');
    textEl.className = 'sl-text';
    textEl.textContent = text || '';

    wrap.appendChild(timeEl);
    wrap.appendChild(srcEl);
    wrap.appendChild(textEl);

    if (ms != null) {
      var msEl = document.createElement('span');
      msEl.className = 'sl-ms';
      msEl.textContent = ms + 'ms';
      wrap.appendChild(msEl);
    }

    streamEl.appendChild(wrap);
    while (streamEl.children.length > STREAM_MAX) {
      streamEl.removeChild(streamEl.firstChild);
    }
    streamEl.scrollTop = streamEl.scrollHeight;
  }

  function parseLogLine(line) {
    var m = String(line || '').match(/^\[[\d:]+\]\s*\[([^\]]+)\]\s*\([^)]+\)\s*(.*)/);
    if (!m) return { rawSource: 'Sys', text: String(line || '') };
    return { rawSource: m[1], text: m[2] };
  }

  function processIncomingLog(line, isReplay) {
    var p = parseLogLine(line);
    var src = p.rawSource;
    var text = p.text;

    if (src === 'ToolCall') {
      var doneM = text.match(/^(\w+)\s+completed in (\d+)ms/);
      if (doneM) {
        addLogLine(doneM[1], 'ok', parseInt(doneM[2], 10));
        addOrUpdateToolRow(doneM[1], 'ok', parseInt(doneM[2], 10));
        return;
      }
      var execM = text.match(/^Executing (\w+)/);
      if (execM) {
        addLogLine(execM[1], 'running');
        addOrUpdateToolRow(execM[1], 'running', null);
        return;
      }
      addLogLine('ToolCall', text);
      return;
    }

    addLogLine(src, text);

    if (src === 'UserText') {
      if (!isReplay && pendingEchoQueue.length && pendingEchoQueue[0] === text) {
        pendingEchoQueue.shift();
        return;
      }
      appendUserMessage(text);
      return;
    }

    if (src === 'Jarvis') {
      finalizeAssistantTurn('Jarvis', text, false);
      return;
    }

    if (src === 'LocalBrain') {
      finalizeAssistantTurn('Local · Qwen', text, false);
      return;
    }

    if (src === 'LocalFallback') {
      if (text.indexOf('Routing to local Ollama agent') === 0) {
        if (!isReplay) setTurnThinking('Thinking locally...');
      } else if (!isReplay || /error|not running|timed out|RAM|not found/i.test(text)) {
        finalizeAssistantTurn('Local · Qwen', text, true);
      }
      return;
    }

    if (src === 'Voice' || src === 'VoiceLocal') {
      if (/error|failed/i.test(text) && !isReplay) {
        finalizeAssistantTurn('Voice', text, true);
      }
    }
  }

  // ── State & Telemetry ────────────────────────────────────────
  var STATE_LABEL = {
    SETUP_REQUIRED: 'Setup required',
    ASLEEP: 'Ready',
    LISTENING: 'Listening',
    CONNECTING: 'Connecting',
    THINKING: 'Thinking',
    EXECUTING: 'Running',
    SPEAKING: 'Speaking',
    MUTED: 'Muted'
  };

  function getStatusDotColor(effective) {
    if (effective === 'LISTENING' || effective === 'CONNECTING' || effective === 'THINKING' || effective === 'EXECUTING' || effective === 'SPEAKING') {
      return 'var(--accent)';
    }
    if (effective === 'MUTED') return 'var(--status-red-dot)';
    if (effective === 'SETUP_REQUIRED') return 'var(--status-amber-dot)';
    return 'var(--text-muted)';
  }

  function applyState(state, muted, offlineMode, activeBrain, liveActive) {
    var s = (state || 'ASLEEP').toUpperCase();
    var isMuted = Boolean(muted);
    var effective = isMuted ? 'MUTED' : s;
    _currentState = s;
    _currentMuted = isMuted;

    if (typeof liveActive === 'boolean') {
      _liveCallActive = liveActive;
    } else if (s === 'ASLEEP' || s === 'SETUP_REQUIRED') {
      _liveCallActive = false;
    } else if (s === 'LISTENING' || s === 'CONNECTING' || s === 'SPEAKING') {
      _liveCallActive = !Boolean(offlineMode);
    }

    var label = STATE_LABEL[effective] || effective;
    var sDot = qs('statusDot');
    if (sDot) sDot.style.background = getStatusDotColor(effective);
    var sLbl = qs('stateLabel');
    if (sLbl) sLbl.textContent = label;

    // Pill Status & Trigger
    var pBadge = qs('pillStatusBadge');
    var pTxt = qs('pillStatusText');
    var pTrigTxt = qs('pillTriggerText');
    var pVoiceBtn = qs('pillVoiceBtn');
    var dTopStatus = qs('drawerTopStatus');

    if (pTxt) pTxt.textContent = label;
    if (dTopStatus) dTopStatus.textContent = label;
    if (pBadge) {
      pBadge.className = 'pill-status-badge';
      if (_activeApproval) {
        pBadge.classList.add('is-amber');
        if (pTxt) pTxt.textContent = 'Approval';
      } else if (isMuted) {
        pBadge.classList.add('is-red');
      } else if (s === 'LISTENING' || s === 'CONNECTING' || s === 'SPEAKING' || s === 'THINKING' || s === 'EXECUTING') {
        pBadge.classList.add('is-accent');
      } else if (s === 'SETUP_REQUIRED') {
        pBadge.classList.add('is-amber');
      }
    }
    if (pTrigTxt) {
      if (_activeApproval) {
        pTrigTxt.textContent = 'Review action...';
        pTrigTxt.classList.remove('is-idle');
      } else if (s === 'LISTENING' || s === 'CONNECTING') {
        pTrigTxt.textContent = 'Listening...';
        pTrigTxt.classList.remove('is-idle');
      } else if (s === 'SPEAKING') {
        pTrigTxt.textContent = 'Speaking...';
        pTrigTxt.classList.remove('is-idle');
      } else if (s === 'THINKING' || s === 'EXECUTING') {
        pTrigTxt.textContent = 'Working...';
        pTrigTxt.classList.remove('is-idle');
      } else {
        pTrigTxt.textContent = 'Ask Jarvis...';
        pTrigTxt.classList.add('is-idle');
      }
    }
    if (pVoiceBtn) {
      pVoiceBtn.classList.toggle('is-active', s === 'LISTENING' || s === 'CONNECTING' || s === 'SPEAKING');
    }
    var dMicBtn = qs('drawerMicBtn');
    if (dMicBtn) {
      dMicBtn.classList.toggle('is-active', s === 'LISTENING' || s === 'CONNECTING' || s === 'SPEAKING');
    }

    // Brain mode switch & Drawer tag
    var isLocal = Boolean(offlineMode) || activeBrain === 'local' || activeBrain === 'Local Ollama';
    currentOfflineMode = isLocal;
    var cBtn = qs('brainCloudBtn');
    var lBtn = qs('brainLocalBtn');
    if (cBtn) cBtn.classList.toggle('active', !isLocal);
    if (lBtn) lBtn.classList.toggle('active', isLocal);

    var hSel = qs('headerModelSelect');
    if (hSel) {
      hSel.disabled = isLocal;
      hSel.value = currentCloudModelMode;
    }

    var modeMap = { auto: 'Auto', fast: '3.5 Flash-Lite', balanced: '4 Hydrogen', deep: '4 Carbon' };
    var tag = qs('drawerEngineTag');
    if (tag) {
      tag.textContent = isLocal ? 'Local · Qwen' : ('Cloud · ' + (modeMap[currentCloudModelMode] || 'Auto'));
    }

    // Live Voice Banner
    var liveBanner = qs('wsLiveBanner');
    if (liveBanner) liveBanner.classList.toggle('hidden', !_liveCallActive || isLocal);

    var liveMuteBtn = qs('liveBannerMuteBtn');
    if (liveMuteBtn) liveMuteBtn.textContent = isMuted ? 'Unmute' : 'Mute';

    // Composer controls
    var wakeBtn = qs('dockSleep');
    if (wakeBtn) wakeBtn.classList.toggle('active-sleep', s === 'LISTENING' || s === 'CONNECTING');
    var wakeLbl = qs('wakeBtnLabel');
    if (wakeLbl) wakeLbl.textContent = s === 'LISTENING' ? 'Listening' : 'Live Voice';

    var stopSpeakBtn = qs('dockStopSpeak');
    var isSpeaking = s === 'SPEAKING';
    if (stopSpeakBtn) {
      stopSpeakBtn.classList.toggle('hidden', !isSpeaking);
      stopSpeakBtn.classList.toggle('active-speak', isSpeaking);
    }

    var muteBtn = qs('dockMute');
    if (muteBtn) muteBtn.classList.toggle('active-mute', isMuted);
    var muteLbl = qs('muteBtnLabel');
    if (muteLbl) muteLbl.textContent = isMuted ? 'Muted' : 'Mute';
  }

  function applyTelemetry(d) {
    if (!d) return;
    var hw = d.hardware || {};
    var j = d.jarvis || {};

    var cpu = Number(hw.cpu_pct || 0);
    qs('cpuVal').textContent = cpu.toFixed(0) + '%';
    var cpuBar = qs('cpuBar');
    cpuBar.style.width = clamp(cpu, 0, 100) + '%';
    cpuBar.style.background = cpu > 80 ? 'var(--status-red-dot)' : cpu > 60 ? 'var(--status-amber-dot)' : 'var(--text-secondary)';

    var ramUsed = Number(hw.ram_used_gb || 0);
    var ramTot = Number(hw.ram_total_gb || 0);
    var ramPct = Number(hw.ram_pct || 0);
    qs('ramVal').textContent = ramUsed.toFixed(1) + ' GB';
    qs('ramSub').textContent = ramUsed.toFixed(1) + ' / ' + ramTot.toFixed(1) + ' GB';
    var ramBar = qs('ramBar');
    ramBar.style.width = clamp(ramPct, 0, 100) + '%';
    ramBar.style.background = ramPct > 85 ? 'var(--status-red-dot)' : ramPct > 70 ? 'var(--status-amber-dot)' : 'var(--text-secondary)';

    if (hw.gpu) {
      var gpuUtil = Number(hw.gpu.utilization_pct || 0);
      var vUsed = Number(hw.gpu.vram_used_gb || 0);
      var vTot = Number(hw.gpu.vram_total_gb || 0);
      var vPct = vTot > 0 ? (vUsed / vTot) * 100 : 0;
      var shortName = String(hw.gpu.gpu_name || hw.gpu.name || 'GPU')
        .replace('NVIDIA GeForce ', '')
        .replace('Laptop GPU', '')
        .trim();

      qs('gpuCell').classList.remove('hidden');
      qs('vramCell').classList.remove('hidden');
      qs('gpuLabel').textContent = shortName;
      qs('gpuVal').textContent = gpuUtil + '%';
      qs('gpuSub').textContent = hw.gpu.temp_c != null ? hw.gpu.temp_c + ' °C' : '—';
      var gpuBar = qs('gpuBar');
      gpuBar.style.width = clamp(gpuUtil, 0, 100) + '%';
      gpuBar.style.background = gpuUtil > 80 ? 'var(--status-red-dot)' : gpuUtil > 60 ? 'var(--status-amber-dot)' : 'var(--text-secondary)';

      qs('vramVal').textContent = vUsed.toFixed(2) + ' GB';
      qs('vramSub').textContent = vUsed.toFixed(2) + ' / ' + vTot.toFixed(1) + ' GB';
      var vBar = qs('vramBar');
      vBar.style.width = clamp(vPct, 0, 100) + '%';
      vBar.style.background = vPct > 85 ? 'var(--status-red-dot)' : vPct > 70 ? 'var(--status-amber-dot)' : 'var(--text-secondary)';
    } else {
      qs('gpuCell').classList.add('hidden');
      qs('vramCell').classList.add('hidden');
    }

    if (hw.battery) {
      var bp = Number(hw.battery.percent || 0);
      qs('battVal').textContent = bp.toFixed(0) + '%';
      var isBatEco =
        (d.power_profile === 'battery' || j.power_profile === 'battery') &&
        (j.offline_mode || j.active_brain === 'local');
      qs('battSub').textContent = hw.battery.plugged
        ? 'Charging'
        : isBatEco
        ? 'On Battery · Eco · 768px'
        : 'On Battery';
      var bBar = qs('battBar');
      bBar.style.width = clamp(bp, 0, 100) + '%';
      bBar.style.background = bp < 20 && !hw.battery.plugged ? 'var(--status-red-dot)' : 'var(--text-secondary)';
    } else {
      qs('battVal').textContent = 'AC';
      qs('battSub').textContent = 'Plugged in';
      qs('battBar').style.width = '100%';
    }

    var active = 0;
    function modSet(id, on, label) {
      var el = qs(id);
      if (!el) return;
      el.textContent = label || (on ? 'Active' : 'Off');
      el.className = 'mod-val ' + (on ? 'on' : 'off');
      if (on) active++;
    }
    modSet('mWake', j.wake_word_active, j.wake_word_active ? 'Active' : 'Off');
    qs('mTurns').textContent = String(j.memory_turns || 0);
    qs('mTurns').className = 'mod-val ' + (j.memory_turns > 0 ? 'on' : 'off');
    if (j.memory_turns > 0) active++;
    modSet('mOllama', j.ollama_loaded, j.ollama_loaded ? 'Ready' : 'Offline');
    modSet('mOnshape', j.onshape_configured, j.onshape_configured ? 'Configured' : 'Off');
    qs('mDoc').textContent = 'Active';
    qs('mDoc').className = 'mod-val on';
    active++;

    var mcpOn = (j.mcp_connected || 0) > 0;
    qs('mMcp').textContent = (j.mcp_connected || 0) + '/' + (j.mcp_configured || 0);
    qs('mMcp').className = 'mod-val ' + (mcpOn ? 'on' : 'off');
    if (mcpOn) active++;

    var gActive = Boolean(j.gestures_active);
    var gmRaw = String(j.gesture_mode || 'desktop').toLowerCase();
    var gmLbl = gmRaw === 'media' ? 'Media' : (gmRaw === 'cad' ? 'CAD' : 'Desktop');
    qs('mGestures').textContent = gActive ? ('Active · ' + gmLbl) : 'Off';
    qs('mGestures').className = 'mod-val ' + (gActive ? 'on' : 'off');
    var mPill = qs('mGestureModePill');
    if (mPill) {
      mPill.classList.toggle('hidden', !gActive);
      mPill.dataset.currentMode = gmRaw;
      mPill.textContent = gmRaw === 'media' ? 'Switch Desktop' : 'Switch Media';
    }
    if (gActive) active++;

    qs('modCount').textContent = String(active);
    applyState(j.state, j.muted, j.offline_mode, j.active_brain, typeof j.live_active === 'boolean' ? j.live_active : undefined);
  }

  function toggleModules() {
    var body = qs('modulesBody');
    var chev = qs('chevron');
    var open = body.classList.toggle('open');
    chev.classList.toggle('open', open);
  }

  function toggleDebugStream() {
    var s = qs('stream');
    var c = qs('logChevron');
    var collapsed = s.classList.toggle('collapsed');
    c.classList.toggle('open', !collapsed);
  }

  // ── Reactive 4-Bar Pill Equalizer & 14-Bar Live Waveform ─────
  var _animTime = 0;

  function getCssVar(name) {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  }

  function setupCanvasHiDPI(canvas) {
    if (!canvas) return null;
    var rect = canvas.getBoundingClientRect();
    if (!rect.width || !rect.height) return null;
    var dpr = Math.min(window.devicePixelRatio || 1, 2);
    var tw = Math.round(rect.width * dpr);
    var th = Math.round(rect.height * dpr);
    if (canvas.width !== tw || canvas.height !== th) {
      canvas.width = tw;
      canvas.height = th;
    }
    var ctx = canvas.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    return { ctx: ctx, w: rect.width, h: rect.height };
  }

  function drawRoundedBar(ctx, x, y, w, h, r) {
    if (typeof ctx.roundRect === 'function') {
      ctx.beginPath();
      ctx.roundRect(x, y, w, h, r);
      ctx.fill();
    } else {
      ctx.fillRect(x, y, w, h);
    }
  }

  function renderVisualizers() {
    _animTime += 0.045;
    var accent = getCssVar('--accent') || '#1C1B19';
    var primary = getCssVar('--text-primary') || '#ECEAE4';

    var barColor = primary;
    if (_activeApproval) barColor = getCssVar('--status-amber-dot') || '#D9A04A';
    else if (_currentMuted) barColor = getCssVar('--status-red-dot') || '#D96B63';
    else if (_currentState === 'LISTENING' || _currentState === 'CONNECTING' || _currentState === 'SPEAKING' || _currentState === 'THINKING' || _currentState === 'EXECUTING') {
      barColor = accent;
    }

    if (hudMode === 'pill') {
      var pillMeta = setupCanvasHiDPI(qs('pillVisualizer'));
      if (pillMeta) {
        var ctx = pillMeta.ctx;
        var w = pillMeta.w;
        var h = pillMeta.h;
        ctx.clearRect(0, 0, w, h);

        var bars = 4;
        var barW = 2.6;
        var gap = 2.8;
        var totalW = bars * barW + (bars - 1) * gap;
        var startX = (w - totalW) / 2;

        var activeVoice = _currentState === 'LISTENING' || _currentState === 'SPEAKING' || _currentState === 'CONNECTING';
        var energy = activeVoice ? 1.0 : ((_currentState === 'THINKING' || _currentState === 'EXECUTING') ? 0.65 : 0.22);
        var speed = activeVoice ? 3.2 : 1.15;

        ctx.fillStyle = barColor;
        for (var i = 0; i < bars; i++) {
          var centerWeight = (i === 1 || i === 2) ? 1.0 : 0.78;
          var wave = Math.sin(_animTime * speed + i * 1.15) * 0.5 + 0.5;
          var barH = Math.max(4, (4.5 + wave * 12.5 * energy) * centerWeight);
          drawRoundedBar(ctx, startX + i * (barW + gap), (h - barH) / 2, barW, barH, 2);
        }
      }
    }

    if (_liveCallActive && hudMode === 'workspace' && currentView === 'chat') {
      var liveMeta = setupCanvasHiDPI(qs('wsLiveCanvas'));
      if (liveMeta) {
        var lCtx = liveMeta.ctx;
        var lw = liveMeta.w;
        var lh = liveMeta.h;
        lCtx.clearRect(0, 0, lw, lh);
        var count = 14;
        var bw = 2.6;
        var step = lw / count;
        lCtx.fillStyle = accent;
        for (var j = 0; j < count; j++) {
          var amp = Math.sin(_animTime * 3.1 + j * 0.72) * Math.cos(_animTime * 1.3 - j * 0.3);
          var bh = Math.max(4, Math.abs(amp) * (lh - 4));
          drawRoundedBar(lCtx, j * step + 2, (lh - bh) / 2, bw, bh, 2);
        }
      }
    }

    window.requestAnimationFrame(renderVisualizers);
  }

  // ── Actions, Command Sending & AbortController Stop ──────────
  function action(act) {
    return apiFetch('/api/hud/action', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action: act })
    }).catch(function () {});
  }

  function setBrainMode(target) {
    var wantLocal = target === 'local';
    if (wantLocal !== currentOfflineMode) {
      action('toggle_offline_mode');
    }
  }

  function setGenerating(active) {
    _isGenerating = Boolean(active);
    var sendBtn = qs('sendBtn');
    var stopBtn = qs('stopBtn');
    var dSub = qs('drawerSubmitBtn');
    var dStop = qs('drawerStopBtn');
    if (sendBtn) sendBtn.classList.toggle('hidden', _isGenerating);
    if (stopBtn) stopBtn.classList.toggle('hidden', !_isGenerating);
    if (dSub) dSub.classList.toggle('hidden', _isGenerating);
    if (dStop) dStop.classList.toggle('hidden', !_isGenerating);
  }

  function cancelInFlightRequest() {
    if (_inFlightController) {
      try { _inFlightController.abort(); } catch (e) {}
      _inFlightController = null;
    }
    if (_currentState === 'SPEAKING') {
      action('stop_speaking');
    }
    if (activeTurn && !activeTurn.finalized) {
      finalizeAssistantTurn('Jarvis', 'Request cancelled.', false);
    } else {
      setGenerating(false);
    }
    showToast('Stopped');
  }

  var cmdInput = qs('cmdInput');

  function autoResizeComposer() {
    if (!cmdInput) return;
    cmdInput.style.height = 'auto';
    cmdInput.style.height = Math.min(cmdInput.scrollHeight, 160) + 'px';
  }

  if (cmdInput) {
    cmdInput.addEventListener('input', autoResizeComposer);
    cmdInput.addEventListener('keydown', function (ev) {
      if (ev.key === 'Enter' && !ev.shiftKey) {
        ev.preventDefault();
        sendCmd();
      }
    });
  }

  function sendPromptText(rawText, fromDrawer) {
    var txt = String(rawText || '').trim();
    if (!txt) return;

    if (fromDrawer && txt.indexOf('/') === 0 && runSlashCommand(txt)) {
      return;
    }

    if (_inFlightController) {
      try { _inFlightController.abort(); } catch (e) {}
    }
    var ctrl = (typeof AbortController === 'function') ? new AbortController() : null;
    _inFlightController = ctrl;
    setGenerating(true);

    pendingEchoQueue.push(txt);
    appendUserMessage(txt);
    if (currentOfflineMode) {
      setTurnThinking('Thinking locally...');
    } else {
      setTurnThinking('Thinking...');
    }
    if (fromDrawer) {
      _lastDrawerCard = {
        type: 'reply',
        badge: currentOfflineMode ? 'Local · Qwen' : 'Cloud',
        time: formatShortTime(),
        text: currentOfflineMode ? 'Thinking locally...' : 'Thinking...',
        steps: []
      };
      renderDrawerBody();
    }

    apiFetch('/api/hud/command', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text: txt, session_id: activeChatSessionId || null }),
      signal: ctrl ? ctrl.signal : undefined
    })
      .then(function (r) {
        return r.text().then(function (rawBody) {
          return { ok: r.ok, status: r.status, statusText: r.statusText, data: parseJsonSafe(rawBody), rawText: rawBody };
        });
      })
      .then(function (resp) {
        if (_inFlightController === ctrl) _inFlightController = null;
        var res = resp.data;
        if (!resp.ok || !res || !res.ok) {
          var fallbackMsg = (!resp.ok && resp.statusText) ? resp.statusText : 'Command failed.';
          if (!resp.ok && !res && resp.rawText) {
            fallbackMsg = String(resp.rawText).trim().slice(0, 200) || fallbackMsg;
          }
          finalizeAssistantTurn('Jarvis', formatApiError(res, resp.status, fallbackMsg), true);
          return;
        }
        if (res.session_id) {
          activeChatSessionId = String(res.session_id);
          loadChatSessions({ autoSelectLatest: false });
        }
        var modelBadge = res.model_label || formatModelBadge(res.model_used);
        if (modelBadge && activeTurn && !activeTurn.finalized) {
          setTurnModelBadge(modelBadge);
        } else if (modelBadge && !res.reply) {
          setTurnModelBadge(modelBadge);
        }
        if (res.source === 'task_engine' && res.task_id) {
          if (activeTurn && !activeTurn.finalized) {
            finalizeAssistantTurn('TaskEngine', res.reply || ('Started task ' + res.task_id), false, '', res.display_status || 'pending');
          } else {
            setGenerating(false);
          }
          selectTask(res.task_id, true);
          showToast('Task started');
          return;
        }
        // Fallback render if WebSocket disconnected or direct reply returned (e.g., Tier-0 procedure)
        if (res.reply && ((!ws || ws.readyState !== 1) || res.source === 'procedure_cache') && activeTurn && !activeTurn.finalized) {
          var label = res.source === 'procedure_cache' ? 'Procedure Cache' : (modelBadge ? 'Jarvis' : 'Local · Qwen');
          finalizeAssistantTurn(label, res.reply, false, '', modelBadge);
        } else if (!res.reply && activeTurn && !activeTurn.finalized) {
          // Keep Stop active briefly until WS delivers final turn
        } else {
          setGenerating(false);
        }
      })
      .catch(function (err) {
        if (_inFlightController === ctrl) _inFlightController = null;
        if (err && err.name === 'AbortError') {
          setGenerating(false);
          return;
        }
        finalizeAssistantTurn('System', 'Failed to reach local backend.', true);
      });
  }

  function sendCmd() {
    if (!cmdInput) return;
    var txt = (cmdInput.value || '').trim();
    if (!txt) return;
    cmdInput.value = '';
    autoResizeComposer();
    sendPromptText(txt, false);
  }

  function useStarter(text) {
    switchView('chat');
    if (cmdInput) {
      cmdInput.value = text;
      autoResizeComposer();
    }
    sendPromptText(text, false);
  }

  // ── Procedures View ──────────────────────────────────────────
  var cachedProcedures = [];

  function setTableEmptyRow(tbody, msg) {
    if (!tbody) return;
    var tr = document.createElement('tr');
    var td = document.createElement('td');
    td.colSpan = 6;
    td.className = 'empty-cell';
    td.textContent = msg;
    tr.appendChild(td);
    tbody.replaceChildren(tr);
  }

  function loadProcedures() {
    var tbody = qs('procTableBody');
    apiFetch('/api/procedures')
      .then(function (r) { return r.json(); })
      .then(function (res) {
        cachedProcedures = (res && Array.isArray(res.procedures)) ? res.procedures : [];
        renderProcedures();
      })
      .catch(function () {
        setTableEmptyRow(tbody, 'Could not load procedures.');
      });
  }

  function renderProcedures() {
    var tbody = qs('procTableBody');
    if (!tbody) return;
    var q = (qs('procSearch').value || '').trim().toLowerCase();
    var rows = cachedProcedures.filter(function (p) {
      if (!q) return true;
      var toolsStr = Array.isArray(p.tools) ? p.tools.join(' ').toLowerCase() : '';
      return String(p.intent_template || '').toLowerCase().indexOf(q) !== -1 || toolsStr.indexOf(q) !== -1;
    });

    if (!rows.length) {
      setTableEmptyRow(tbody, 'No matching procedures found.');
      return;
    }

    tbody.replaceChildren();
    rows.forEach(function (p) {
      var tr = document.createElement('tr');

      var intentTd = document.createElement('td');
      intentTd.textContent = p.intent_template || '';
      tr.appendChild(intentTd);

      var toolsTd = document.createElement('td');
      var tools = (Array.isArray(p.tools) && p.tools.length) ? p.tools : ['—'];
      tools.forEach(function (t) {
        var pill = document.createElement('span');
        pill.className = 'mono-pill';
        pill.textContent = String(t);
        toolsTd.appendChild(pill);
      });
      tr.appendChild(toolsTd);

      var statusTd = document.createElement('td');
      var statusSpan = document.createElement('span');
      statusSpan.className = p.status === 'stale' ? 'proc-status stale' : 'proc-status';
      statusSpan.textContent = String(p.status || 'active');
      statusTd.appendChild(statusSpan);
      tr.appendChild(statusTd);

      var countsTd = document.createElement('td');
      countsTd.textContent = Number(p.success_count || 0) + ' / ' + Number(p.fail_count || 0);
      tr.appendChild(countsTd);

      var lastTd = document.createElement('td');
      lastTd.textContent = p.last_used ? String(p.last_used).replace('T', ' ') : '—';
      tr.appendChild(lastTd);

      var actionTd = document.createElement('td');
      actionTd.style.textAlign = 'right';
      var delBtn = document.createElement('button');
      delBtn.className = 'btn-ghost-danger';
      delBtn.type = 'button';
      delBtn.textContent = 'Delete';
      delBtn.addEventListener('click', function () {
        deleteProcedure(p.id);
      });
      actionTd.appendChild(delBtn);
      tr.appendChild(actionTd);

      tbody.appendChild(tr);
    });
  }

  function deleteProcedure(id) {
    apiFetch('/api/procedures/' + encodeURIComponent(id), { method: 'DELETE' })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (res && res.ok) {
          cachedProcedures = cachedProcedures.filter(function (p) { return p.id !== id; });
          renderProcedures();
        }
      })
      .catch(function () {});
  }

  // ── Autonomous Tasks View & Live SSE Approvals ───────────────
  var _tasksCache = [];
  var _selectedTaskId = null;
  var _selectedTask = null;
  var _pendingTaskApproval = null;
  var _taskEventLines = [];
  var _taskStreamAbort = null;
  var _taskLastSeq = 0;
  var _taskApprovalTimer = null;
  var _taskReconnectTimer = null;
  var _expandedTaskSteps = {};
  var _renderedTaskReplyIds = {};

  function _clearTaskApprovalTimer() {
    if (_taskApprovalTimer) {
      clearInterval(_taskApprovalTimer);
      _taskApprovalTimer = null;
    }
  }

  function _stopTaskStream() {
    if (_taskReconnectTimer) {
      clearTimeout(_taskReconnectTimer);
      _taskReconnectTimer = null;
    }
    if (_taskStreamAbort) {
      try { _taskStreamAbort.abort(); } catch (e) {}
      _taskStreamAbort = null;
    }
  }

  function _taskEffectiveStatus(task, approval) {
    if (approval) return 'waiting_approval';
    if (!task) return 'pending';
    return String(task.display_status || task.status || 'pending').toLowerCase();
  }

  function _updateTaskNavBadge(tasksList) {
    var badge = qs('navTasksBadge');
    if (!badge) return;
    var hasWaitingHigh = false;
    var hasWaiting = false;
    var hasActive = false;
    var rows = Array.isArray(tasksList) ? tasksList : _tasksCache;
    if (_pendingTaskApproval) {
      hasWaiting = true;
      if (String(_pendingTaskApproval.tier || '').toUpperCase() === 'HIGH_RISK') {
        hasWaitingHigh = true;
      }
    }
    rows.forEach(function (t) {
      var st = String(t.display_status || t.status || '').toLowerCase();
      if (st === 'waiting_approval') hasWaiting = true;
      if (st === 'running' || st === 'planning' || t.is_active) hasActive = true;
    });
    badge.className = 'nav-dot-badge';
    if (hasWaitingHigh) {
      badge.classList.add('is-waiting');
    } else if (hasWaiting) {
      badge.classList.add('is-confirm');
    } else if (!hasActive) {
      badge.classList.add('hidden');
    }
  }

  function _renderChatActiveTaskBar() {
    var bar = qs('chatActiveTaskBar');
    if (!bar) return;
    var st = _taskEffectiveStatus(_selectedTask, _pendingTaskApproval);
    var showBar = Boolean(_selectedTask && (st === 'planning' || st === 'running' || st === 'waiting_approval' || st === 'paused'));
    bar.classList.toggle('hidden', !showBar);
    if (!showBar) return;

    var badgeEl = qs('chatTaskStatusBadge');
    if (badgeEl) {
      badgeEl.className = 'task-status-badge status-' + st;
      badgeEl.textContent = st;
    }
    var goalEl = qs('chatTaskGoal');
    if (goalEl) goalEl.textContent = String(_selectedTask.goal || '');

    var canPause = (st === 'planning' || st === 'running' || st === 'waiting_approval');
    var canResume = (st === 'paused' || st === 'failed');
    if (qs('chatTaskPauseBtn')) qs('chatTaskPauseBtn').classList.toggle('hidden', !canPause);
    if (qs('chatTaskResumeBtn')) qs('chatTaskResumeBtn').classList.toggle('hidden', !canResume);
  }

  function _appendTaskEventLine(ev) {
    if (!ev || !ev.type) return;
    var parts = [formatShortTime(), String(ev.type).toUpperCase()];
    if (ev.model) parts.push('model=' + ev.model);
    if (ev.step_index != null) parts.push('step=' + ev.step_index);
    if (ev.tool || ev.tool_name) parts.push('tool=' + (ev.tool || ev.tool_name));
    if (ev.status) parts.push('status=' + ev.status);
    if (typeof ev.verified === 'boolean') parts.push(ev.verified ? 'PASS' : 'FAIL');
    if (ev.reason) parts.push(String(ev.reason).slice(0, 90));
    if (ev.error) parts.push('err=' + String(ev.error).slice(0, 100));
    _taskEventLines.push(parts.join(' · '));
    if (_taskEventLines.length > 80) _taskEventLines.shift();
    var box = qs('activeTaskEvents');
    if (!box) return;
    var div = document.createElement('div');
    div.className = 'task-event-line';
    div.textContent = _taskEventLines[_taskEventLines.length - 1];
    box.appendChild(div);
    while (box.children.length > 80) box.removeChild(box.firstChild);
    box.scrollTop = box.scrollHeight;
  }

  function _renderTaskApprovalCard(approval) {
    _clearTaskApprovalTimer();
    var card = qs('taskApprovalCard');
    if (!card) return;
    if (!approval || !approval.approval_id) {
      card.classList.add('hidden');
      return;
    }

    var isHigh = String(approval.tier || '').toUpperCase() === 'HIGH_RISK';
    card.className = 'approval-card task-approval-card ' + (isHigh ? 'tier-high-risk' : 'tier-confirm');

    var tierEl = qs('taskApprovalTierBadge');
    if (tierEl) {
      tierEl.textContent = isHigh ? 'HIGH_RISK' : 'CONFIRM';
      tierEl.className = 'approval-badge ' + (isHigh ? 'high-risk' : 'confirm');
    }
    var voiceBadgeEl = qs('taskApprovalVoiceBadge');
    if (voiceBadgeEl) {
      voiceBadgeEl.textContent = approval.voice_hint
        ? String(approval.voice_hint)
        : (isHigh ? 'Manual HUD approval required' : "Voice: say 'approve' or 'deny'");
      voiceBadgeEl.className = 'approval-voice-badge ' + (isHigh ? 'is-manual' : 'is-voice');
    }
    var escBadgeEl = qs('taskApprovalEscalatedBadge');
    if (escBadgeEl) {
      var escReason = String(approval.escalated_reason || '').trim();
      escBadgeEl.textContent = escReason ? escReason.replace('sensitive_escalated:', 'Sensitive: ') : '';
      escBadgeEl.classList.toggle('hidden', !escReason);
    }
    if (qs('taskApprovalTool')) qs('taskApprovalTool').textContent = String(approval.tool || 'unknown');
    if (qs('taskApprovalPrompt')) qs('taskApprovalPrompt').textContent = String(approval.prompt || 'Approve this action?');
    if (qs('taskApprovalTarget')) qs('taskApprovalTarget').textContent = String(approval.target || '(unspecified)');
    if (qs('taskApprovalArgs')) {
      var argsText = String(approval.args_preview || '{}');
      if (approval.truncated && Number(approval.args_total_chars || 0) > 0) {
        argsText += '\n[truncated — total ' + String(approval.args_total_chars) + ' chars]';
      }
      qs('taskApprovalArgs').textContent = argsText;
    }

    var confirmWrap = qs('taskHighRiskConfirmWrap');
    var confirmChk = qs('taskHighRiskConfirmCheck');
    var approveBtn = qs('taskApprovalApproveBtn');
    var allowSimilarBtn = qs('taskApprovalAllowSimilarBtn');
    if (confirmChk) confirmChk.checked = false;
    if (confirmWrap) confirmWrap.classList.toggle('hidden', !isHigh);
    if (approveBtn) approveBtn.disabled = isHigh;
    if (allowSimilarBtn) allowSimilarBtn.classList.toggle('hidden', isHigh);

    var timerEl = qs('taskApprovalTimer');
    var barEl = qs('taskApprovalCountdownBar');
    var totalSec = Math.max(1, Number(approval.timeout_sec || 300));
    var totalMs = totalSec * 1000;
    var deadlineMs = Date.now() + totalMs;

    function tick() {
      var remMs = Math.max(0, deadlineMs - Date.now());
      var remSec = Math.ceil(remMs / 1000);
      var pct = Math.max(0, Math.min(100, (remMs / totalMs) * 100));
      if (timerEl) timerEl.textContent = remSec + 's';
      if (barEl) barEl.style.width = pct.toFixed(1) + '%';
      if (remMs <= 0) _clearTaskApprovalTimer();
    }
    tick();
    _taskApprovalTimer = setInterval(tick, 250);
  }

  function _renderActiveTask() {
    var emptyEl = qs('activeTaskEmpty');
    var bodyEl = qs('activeTaskBody');
    if (!emptyEl || !bodyEl) return;

    if (!_selectedTask) {
      emptyEl.classList.remove('hidden');
      bodyEl.classList.add('hidden');
      _renderChatActiveTaskBar();
      _updateTaskNavBadge();
      return;
    }

    emptyEl.classList.add('hidden');
    bodyEl.classList.remove('hidden');

    var st = _taskEffectiveStatus(_selectedTask, _pendingTaskApproval);
    var statusBadge = qs('activeTaskStatusBadge');
    if (statusBadge) {
      statusBadge.className = 'task-status-badge status-' + st;
      statusBadge.textContent = st;
    }
    var modelEl = qs('activeTaskModel');
    if (modelEl) {
      var mName = String(_selectedTask.active_model || '').trim();
      modelEl.textContent = mName;
      modelEl.classList.toggle('hidden', !mName);
    }

    var steps = Array.isArray(_selectedTask.steps) ? _selectedTask.steps : [];
    var verifiedCnt = steps.filter(function (s) { return s.status === 'verified'; }).length;
    if (qs('activeTaskStepSummary')) {
      qs('activeTaskStepSummary').textContent = verifiedCnt + ' / ' + steps.length + ' verified';
    }
    if (qs('activeTaskGoal')) {
      qs('activeTaskGoal').textContent = String(_selectedTask.goal || '');
    }

    var errEl = qs('activeTaskError');
    if (errEl) {
      var errTxt = String(_selectedTask.error_summary || '').trim();
      errEl.textContent = errTxt;
      errEl.classList.toggle('hidden', !errTxt);
    }

    var resBox = qs('activeTaskResultBox');
    var resText = qs('activeTaskResultText');
    if (resBox && resText) {
      var outTxt = String(_selectedTask.final_output || '').trim();
      var showOut = Boolean(st === 'completed' && outTxt);
      resText.textContent = outTxt;
      resBox.classList.toggle('hidden', !showOut);
    }

    var canPause = (st === 'planning' || st === 'running' || st === 'waiting_approval');
    var canResume = (st === 'paused' || st === 'failed' || st === 'pending');
    var canCancel = (st === 'planning' || st === 'running' || st === 'waiting_approval' || st === 'paused' || st === 'pending');
    if (qs('taskPauseBtn')) qs('taskPauseBtn').classList.toggle('hidden', !canPause);
    if (qs('taskResumeBtn')) qs('taskResumeBtn').classList.toggle('hidden', !canResume);
    if (qs('taskCancelBtn')) qs('taskCancelBtn').classList.toggle('hidden', !canCancel);

    _renderTaskApprovalCard(_pendingTaskApproval);

    var stepsBox = qs('activeTaskSteps');
    if (stepsBox) {
      stepsBox.replaceChildren();
      if (!steps.length) {
        var waitDiv = document.createElement('div');
        waitDiv.className = 'history-empty';
        waitDiv.textContent = (st === 'failed' || st === 'completed') ? 'No steps recorded.' : 'Waiting for plan...';
        stepsBox.appendChild(waitDiv);
      } else {
        steps.forEach(function (s) {
          var sIdx = (s.step_index != null ? s.step_index : 0);
          var stepKey = String(_selectedTask.task_id || '') + ':' + String(sIdx);
          var actualOut = String(s.actual_result || '').trim();
          var hasOutput = Boolean(actualOut);
          var isOpen = Boolean(hasOutput && _expandedTaskSteps[stepKey]);

          var row = document.createElement('div');
          row.className = 'task-step-row' + (hasOutput ? ' has-output' : '') + (isOpen ? ' open' : '');
          var sst = String(s.status || 'pending').toLowerCase();

          var head = document.createElement('div');
          head.className = 'task-step-head';

          var icon = document.createElement('span');
          icon.className = 'task-step-icon st-' + sst;
          icon.textContent = sst === 'verified' ? '✓' : (sst === 'failed' ? '!' : (sst === 'running' ? '•' : String(sIdx + 1)));

          var main = document.createElement('div');
          main.className = 'task-step-main';

          var desc = document.createElement('div');
          desc.className = 'task-step-desc';
          desc.textContent = String(s.description || '');

          var meta = document.createElement('div');
          meta.className = 'task-step-meta';
          var stTag = document.createElement('span');
          stTag.textContent = sst;
          meta.appendChild(stTag);
          if (s.tool_name) {
            var toolPill = document.createElement('span');
            toolPill.className = 'mono-pill';
            toolPill.textContent = String(s.tool_name);
            meta.appendChild(toolPill);
          }
          if (s.latency_ms) {
            var latEl = document.createElement('span');
            latEl.textContent = formatDurationShort(s.latency_ms);
            meta.appendChild(latEl);
          }
          main.appendChild(desc);
          main.appendChild(meta);
          head.appendChild(icon);
          head.appendChild(main);

          if (hasOutput) {
            var chev = document.createElement('span');
            chev.className = 'task-step-chev';
            chev.textContent = '▸';
            chev.setAttribute('aria-hidden', 'true');
            head.appendChild(chev);

            var outEl = document.createElement('pre');
            outEl.className = 'task-step-output';
            outEl.textContent = actualOut;
            outEl.addEventListener('click', function (ev) { ev.stopPropagation(); });

            row.setAttribute('role', 'button');
            row.tabIndex = 0;
            row.setAttribute('aria-expanded', isOpen ? 'true' : 'false');
            var toggleStep = function () {
              var nextOpen = !row.classList.contains('open');
              row.classList.toggle('open', nextOpen);
              row.setAttribute('aria-expanded', nextOpen ? 'true' : 'false');
              _expandedTaskSteps[stepKey] = nextOpen;
            };
            row.addEventListener('click', toggleStep);
            row.addEventListener('keydown', function (ev) {
              if (ev.key === 'Enter' || ev.key === ' ') {
                ev.preventDefault();
                toggleStep();
              }
            });

            row.appendChild(head);
            row.appendChild(outEl);
          } else {
            row.appendChild(head);
          }

          stepsBox.appendChild(row);
        });
      }
    }

    _renderChatActiveTaskBar();
    _updateTaskNavBadge();

    var usageFooter = qs('activeTaskUsageFooter');
    var usageBadge = qs('activeTaskUsageBadge');
    if (usageFooter && usageBadge) {
      var uIn = Number(_selectedTask.input_tokens || 0);
      var uCached = Number(_selectedTask.cached_input_tokens || 0);
      var uOut = Number(_selectedTask.output_tokens || 0);
      var uCost = Number(_selectedTask.estimated_cost_usd || 0);
      var hasUsage = (uIn > 0 || uOut > 0 || uCost > 0);
      if (hasUsage) {
        var cachedPart = uCached > 0 ? (' (' + uCached.toLocaleString() + ' cached)') : '';
        usageBadge.textContent =
          uIn.toLocaleString() + ' in' + cachedPart + ' · ' +
          uOut.toLocaleString() + ' out · ~$' + uCost.toFixed(4);
      } else {
        usageBadge.textContent = '';
      }
      usageFooter.classList.toggle('hidden', !hasUsage);
    }
  }

  function _renderTaskHistory() {
    var listEl = qs('taskHistoryList');
    var countEl = qs('taskHistoryCount');
    if (countEl) countEl.textContent = String(_tasksCache.length);
    if (!listEl) return;
    listEl.replaceChildren();
    if (!_tasksCache.length) {
      var empty = document.createElement('div');
      empty.className = 'history-empty';
      empty.textContent = 'No autonomous tasks recorded yet.';
      listEl.appendChild(empty);
      return;
    }

    _tasksCache.forEach(function (t) {
      var item = document.createElement('div');
      item.className = 'task-history-item' + (_selectedTaskId === t.task_id ? ' selected' : '');
      item.addEventListener('click', function () {
        var stNow = String(t.display_status || t.status || '').toLowerCase();
        var shouldStream = Boolean(t.is_active || stNow === 'running' || stNow === 'planning' || stNow === 'waiting_approval');
        selectTask(t.task_id, shouldStream);
      });

      var main = document.createElement('div');
      main.className = 'task-history-main';

      var top = document.createElement('div');
      top.className = 'task-history-top';
      var st = String(t.display_status || t.status || 'pending').toLowerCase();
      var badge = document.createElement('span');
      badge.className = 'task-status-badge status-' + st;
      badge.textContent = st;
      var goal = document.createElement('span');
      goal.className = 'task-history-goal';
      goal.textContent = String(t.goal || '');
      top.appendChild(badge);
      top.appendChild(goal);

      var counts = t.step_counts || {};
      var subParts = [Number(counts.verified || 0) + '/' + Number(counts.total || 0) + ' verified'];
      if (t.active_model) subParts.push(String(t.active_model));
      if (t.updated_at) subParts.push(String(t.updated_at).replace('T', ' ').slice(0, 19));
      var sub = document.createElement('div');
      sub.className = 'task-history-sub';
      sub.textContent = subParts.join(' · ');

      main.appendChild(top);
      main.appendChild(sub);

      var actions = document.createElement('div');
      actions.className = 'task-history-actions';
      if (st === 'paused' || st === 'failed' || st === 'pending') {
        var rBtn = document.createElement('button');
        rBtn.type = 'button';
        rBtn.className = 'btn-secondary btn-xs';
        rBtn.textContent = 'Resume';
        rBtn.addEventListener('click', function (ev) {
          ev.stopPropagation();
          resumeTaskById(t.task_id);
        });
        actions.appendChild(rBtn);
      }

      item.appendChild(main);
      item.appendChild(actions);
      listEl.appendChild(item);
    });
  }

  var _globalAutonomyMode = 'balanced';
  var _taskModeManuallyPicked = false;

  function loadAutonomySettings() {
    return apiFetch('/api/settings/autonomy')
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (!res || !res.ok) return;
        _globalAutonomyMode = String(res.autonomy_mode || 'balanced').toLowerCase();
        var gSel = qs('globalAutonomySelect');
        if (gSel) gSel.value = _globalAutonomyMode;
        var tSel = qs('taskAutonomyMode');
        if (tSel && !_taskModeManuallyPicked) tSel.value = _globalAutonomyMode;
        var nChk = qs('globalNotificationsToggle');
        if (nChk) nChk.checked = (res.notifications_enabled !== false);
      })
      .catch(function () {});
  }

  function updateAutonomySettings(patch) {
    return apiFetch('/api/settings/autonomy', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(patch || {})
    })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (!res || !res.ok) {
          showToast(formatApiError(res, null, 'Failed updating autonomy settings'));
          return;
        }
        _globalAutonomyMode = String(res.autonomy_mode || 'balanced').toLowerCase();
        var gSel = qs('globalAutonomySelect');
        if (gSel) gSel.value = _globalAutonomyMode;
        var tSel = qs('taskAutonomyMode');
        if (tSel && !_taskModeManuallyPicked) tSel.value = _globalAutonomyMode;
        var nChk = qs('globalNotificationsToggle');
        if (nChk) nChk.checked = (res.notifications_enabled !== false);
        showToast('Autonomy: ' + _globalAutonomyMode + (res.notifications_enabled ? ' · toasts on' : ' · toasts off'));
      })
      .catch(function () {
        showToast('Failed updating autonomy settings');
      });
  }

  function loadTasksList() {
    loadAutonomySettings();
    return apiFetch('/api/tasks?limit=30')
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (!res || !res.ok) return;
        _tasksCache = Array.isArray(res.tasks) ? res.tasks : [];
        _updateTaskNavBadge(_tasksCache);
        _renderTaskHistory();
        if (!_selectedTaskId && _tasksCache.length) {
          var waiting = _tasksCache.find(function (t) { return t.display_status === 'waiting_approval'; });
          var active = _tasksCache.find(function (t) { return t.is_active || t.display_status === 'running' || t.display_status === 'planning'; });
          var pick = waiting || active || _tasksCache[0];
          if (pick && pick.task_id) {
            selectTask(pick.task_id, Boolean(waiting || active));
          }
        }
      })
      .catch(function () {});
  }

  function refreshTaskDetail(taskId) {
    if (!taskId) return Promise.resolve();
    return apiFetch('/api/tasks/' + encodeURIComponent(taskId))
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (!res || !res.ok || !res.task) return;
        if (_selectedTaskId === taskId) {
          _selectedTask = res.task;
          _pendingTaskApproval = res.approval || null;
          _renderActiveTask();
        }
      })
      .catch(function () {});
  }

  function _handleTaskSseEvent(taskId, evType, payload) {
    if (_selectedTaskId !== taskId) return;
    if (payload && payload.seq) _taskLastSeq = Math.max(_taskLastSeq, Number(payload.seq) || 0);

    if (evType === 'snapshot') {
      if (payload.task) _selectedTask = payload.task;
      _pendingTaskApproval = payload.approval || null;
      _renderActiveTask();
      return;
    }

    _appendTaskEventLine(payload || { type: evType });

    if (evType === 'approval_required') {
      _pendingTaskApproval = payload;
      _renderActiveTask();
      showToast('Approval required: ' + String(payload.tool || 'action'));
      return;
    }
    if (evType === 'approval_resolved') {
      if (_pendingTaskApproval && _pendingTaskApproval.approval_id === payload.approval_id) {
        _pendingTaskApproval = null;
      }
      _renderActiveTask();
      return;
    }
    if (evType === 'approval_voice_blocked') {
      showToast(String(payload.message || 'Manual HUD approval required for HIGH_RISK action.'));
      return;
    }
    if (evType === 'planning' && _selectedTask) {
      _selectedTask.display_status = 'planning';
      if (payload.model) _selectedTask.active_model = payload.model;
      _renderActiveTask();
      return;
    }
    if (evType === 'plan' || evType === 'act' || evType === 'verify' || evType === 'error') {
      refreshTaskDetail(taskId);
      return;
    }
    if (evType === 'done') {
      _pendingTaskApproval = null;
      if (_selectedTask) {
        _selectedTask.is_active = false;
        if (payload && payload.status) _selectedTask.status = payload.status;
        if (payload && typeof payload.final_output === 'string' && payload.final_output.trim()) {
          _selectedTask.final_output = payload.final_output;
        }
        if (payload && typeof payload.error === 'string' && payload.error.trim()) {
          _selectedTask.error_summary = payload.error;
        }
        _renderActiveTask();
      }
      refreshTaskDetail(taskId);
      loadTasksList();
    }
  }

  function streamTaskEvents(taskId) {
    _stopTaskStream();
    if (!taskId) return;
    var ctrl = (typeof AbortController === 'function') ? new AbortController() : null;
    _taskStreamAbort = ctrl;
    var url = '/api/tasks/' + encodeURIComponent(taskId) + '/events?after_seq=' + encodeURIComponent(String(_taskLastSeq || 0));

    apiFetch(url, { signal: ctrl ? ctrl.signal : undefined })
      .then(function (resp) {
        if (!resp || !resp.ok || !resp.body || typeof resp.body.getReader !== 'function') {
          return;
        }
        var reader = resp.body.getReader();
        var decoder = new TextDecoder('utf-8');
        var buf = '';
        var curEvent = 'message';
        var curData = [];

        function flushEvent() {
          if (!curData.length) {
            curEvent = 'message';
            return;
          }
          var rawJson = curData.join('\n');
          curData = [];
          var parsed = parseJsonSafe(rawJson) || { type: curEvent };
          _handleTaskSseEvent(taskId, curEvent, parsed);
          curEvent = 'message';
        }

        function pump() {
          return reader.read().then(function (chunk) {
            if (chunk.done) {
              flushEvent();
              if (_selectedTaskId === taskId && _selectedTask && _selectedTask.is_active) {
                _taskReconnectTimer = setTimeout(function () {
                  streamTaskEvents(taskId);
                }, 1500);
              }
              return;
            }
            buf += decoder.decode(chunk.value, { stream: true });
            var lines = buf.split(/\r?\n/);
            buf = lines.pop() || '';
            for (var i = 0; i < lines.length; i++) {
              var line = lines[i];
              if (!line) {
                flushEvent();
              } else if (line.charAt(0) === ':') {
                continue;
              } else if (line.indexOf('event:') === 0) {
                curEvent = line.slice(6).trim() || 'message';
              } else if (line.indexOf('data:') === 0) {
                curData.push(line.slice(5).trim());
              }
            }
            return pump();
          });
        }
        return pump();
      })
      .catch(function (err) {
        if (err && err.name === 'AbortError') return;
        if (_selectedTaskId === taskId && _selectedTask && _selectedTask.is_active) {
          _taskReconnectTimer = setTimeout(function () {
            streamTaskEvents(taskId);
          }, 2000);
        }
      });
  }

  function selectTask(taskId, openStream) {
    if (!taskId) return;
    var changed = (_selectedTaskId !== taskId);
    _selectedTaskId = String(taskId);
    if (changed) {
      _taskLastSeq = 0;
      _taskEventLines = [];
      var evBox = qs('activeTaskEvents');
      if (evBox) evBox.replaceChildren();
    }
    refreshTaskDetail(taskId).then(function () {
      _renderTaskHistory();
      if (openStream) streamTaskEvents(taskId);
    });
  }

  function startTaskFromForm(ev) {
    if (ev && ev.preventDefault) ev.preventDefault();
    var inp = qs('taskGoalInput');
    var goal = inp ? String(inp.value || '').trim() : '';
    if (!goal) {
      showToast('Enter a task goal first');
      return;
    }
    var enableBrowser = Boolean(qs('taskEnableBrowser') && qs('taskEnableBrowser').checked);
    var enableUia = Boolean(qs('taskEnableUia') && qs('taskEnableUia').checked);
    var enableVision = Boolean(qs('taskEnableVision') && qs('taskEnableVision').checked);
    var autonomyMode = (qs('taskAutonomyMode') && qs('taskAutonomyMode').value) || _globalAutonomyMode || 'balanced';
    if (inp) inp.value = '';

    apiFetch('/api/tasks', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        goal: goal,
        enable_browser: enableBrowser,
        enable_uia: enableUia,
        enable_vision: enableVision,
        autonomy_mode: autonomyMode
      })
    })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (!res || !res.ok || !res.task_id) {
          showToast(formatApiError(res, null, 'Failed to start task'));
          return;
        }
        _selectedTask = res.task || null;
        selectTask(res.task_id, true);
        loadTasksList();
        showToast('Task started');
      })
      .catch(function () {
        showToast('Failed to start task');
      });
  }

  function pauseSelectedTask() {
    if (!_selectedTaskId) return;
    apiFetch('/api/tasks/' + encodeURIComponent(_selectedTaskId) + '/pause', { method: 'POST' })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (res && res.ok && res.task) {
          _selectedTask = res.task;
          _pendingTaskApproval = null;
          _renderActiveTask();
          loadTasksList();
          showToast('Task paused');
        }
      })
      .catch(function () {});
  }

  function resumeTaskById(taskId) {
    if (!taskId) return;
    apiFetch('/api/tasks/' + encodeURIComponent(taskId) + '/resume', { method: 'POST' })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (!res || !res.ok) {
          showToast(formatApiError(res, null, 'Could not resume task'));
          return;
        }
        selectTask(taskId, true);
        loadTasksList();
        showToast('Task resumed');
      })
      .catch(function () {});
  }

  function cancelSelectedTask() {
    if (!_selectedTaskId) return;
    apiFetch('/api/tasks/' + encodeURIComponent(_selectedTaskId) + '/cancel', { method: 'POST' })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (res && res.ok && res.task) {
          _selectedTask = res.task;
          _pendingTaskApproval = null;
          _renderActiveTask();
          loadTasksList();
          showToast('Task cancelled');
        }
      })
      .catch(function () {});
  }

  function submitTaskApproval(decision, allowSimilar) {
    if (!_selectedTaskId || !_pendingTaskApproval || !_pendingTaskApproval.approval_id) return;
    var appr = _pendingTaskApproval;
    var isHigh = String(appr.tier || '').toUpperCase() === 'HIGH_RISK';
    var chk = qs('taskHighRiskConfirmCheck');
    var confirmedHigh = Boolean(chk && chk.checked);
    if (decision === 'approve' && isHigh && !confirmedHigh) {
      showToast('Confirm the HIGH_RISK checkbox first');
      return;
    }
    var useAllowSimilar = Boolean(decision === 'approve' && !isHigh && allowSimilar);
    var url = '/api/tasks/' + encodeURIComponent(_selectedTaskId) + '/approvals/' + encodeURIComponent(appr.approval_id);
    apiFetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        decision: decision,
        confirm_high_risk: confirmedHigh,
        allow_similar_for_task: useAllowSimilar
      })
    })
      .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, data: d }; }); })
      .then(function (resp) {
        if (!resp.ok || !resp.data || !resp.data.ok) {
          showToast(formatApiError(resp.data, null, 'Approval failed'));
          return;
        }
        _pendingTaskApproval = null;
        _renderActiveTask();
      })
      .catch(function () {
        showToast('Approval request failed');
      });
  }

  // ── Memory & Sync View ───────────────────────────────────────
  var memProviderFilter = '';
  var memSearchTimer = null;

  function loadMemoryStats() {
    apiFetch('/api/memory/stats')
      .then(function (r) { return r.json(); })
      .then(function (s) {
        if (!s) return;
        qs('localMemSummary').textContent =
          'Local DB: ' + Number(s.turns || 0) + ' turns · ' + Number(s.facts || 0) + ' facts · ' + formatBytes(s.db_size_bytes);
      })
      .catch(function () {});

    apiFetch('/api/memory/bridge-status')
      .then(function (r) { return r.json(); })
      .then(function (b) {
        if (!b || !b.ok) return;
        qs('statExtThreads').textContent = String(b.total_threads != null ? b.total_threads : 0);
        qs('statExtMessages').textContent = String(b.total_messages != null ? b.total_messages : 0);
        var pc = b.provider_counts || {};
        qs('statProviders').textContent =
          'ChatGPT ' + Number(pc.chatgpt || 0) + ' · Claude ' + Number(pc.claude || 0) + ' · Gemini ' + Number(pc.gemini || 0);
        qs('lastSyncLabel').textContent = b.last_sync_at
          ? 'Last sync: ' + String(b.last_sync_at).replace('T', ' ')
          : 'Last sync: Never';
        qs('bridgeUrlVal').textContent = b.bridge_url || 'http://127.0.0.1:8000';
      })
      .catch(function () {});
  }

  function refreshMemoryWorkspace() {
    loadMemoryStats();
    loadMemoryArchive();
  }

  function copyBridgeToken() {
    setInlineMsg('bridgeStatusMsg', 'Fetching token...', '');
    apiFetch('/api/memory/bridge-token', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ rotate: false })
    })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (res && res.ok && res.token) {
          copyToClipboard(res.token, qs('copyBridgeTokenBtn'));
          setInlineMsg('bridgeStatusMsg', 'Token copied to clipboard.', 'ok');
        } else {
          setInlineMsg('bridgeStatusMsg', 'Could not read bridge token.', 'err');
        }
      })
      .catch(function () { setInlineMsg('bridgeStatusMsg', 'Failed to fetch token.', 'err'); });
  }

  function rotateBridgeToken() {
    setInlineMsg('bridgeStatusMsg', 'Rotating token...', '');
    apiFetch('/api/memory/bridge-token', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ rotate: true })
    })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (res && res.ok && res.token) {
          copyToClipboard(res.token, qs('copyBridgeTokenBtn'));
          setInlineMsg('bridgeStatusMsg', 'Rotated & copied new token.', 'ok');
        } else {
          setInlineMsg('bridgeStatusMsg', 'Rotate failed.', 'err');
        }
      })
      .catch(function () { setInlineMsg('bridgeStatusMsg', 'Rotate failed.', 'err'); });
  }

  function openExtensionFolder() {
    apiFetch('/api/memory/open-extension-folder', { method: 'POST' })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (res && res.ok) {
          setInlineMsg('bridgeStatusMsg', 'Opened extension folder.', 'ok');
        } else {
          setInlineMsg('bridgeStatusMsg', (res && res.error) || 'Extension folder unavailable.', 'warn');
        }
      })
      .catch(function () { setInlineMsg('bridgeStatusMsg', 'Could not open folder.', 'err'); });
  }

  function triggerImportPicker() {
    var inp = qs('importFileInput');
    if (inp) inp.click();
  }

  function uploadImportFile(file) {
    if (!file) return;
    setInlineMsg('importResultMsg', 'Importing ' + file.name + '...', '');
    var fd = new FormData();
    fd.append('file', file);
    apiFetch('/api/memory/import', { method: 'POST', body: fd })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (res && res.ok) {
          setInlineMsg(
            'importResultMsg',
            res.threads_imported + ' thread(s), ' + res.messages_inserted + ' message(s) added, ' + res.messages_skipped + ' duplicate(s) skipped.',
            'ok'
          );
          refreshMemoryWorkspace();
        } else {
          setInlineMsg('importResultMsg', (res && res.error) || 'Import failed.', 'err');
        }
      })
      .catch(function () { setInlineMsg('importResultMsg', 'Upload failed.', 'err'); });
  }

  function handleImportFileInput(input) {
    var f = input.files && input.files[0];
    if (f) uploadImportFile(f);
    input.value = '';
  }

  (function wireDropzone() {
    var dz = qs('importDropzone');
    if (!dz) return;
    dz.addEventListener('dragover', function (ev) {
      ev.preventDefault();
      dz.classList.add('dragover');
    });
    dz.addEventListener('dragleave', function () {
      dz.classList.remove('dragover');
    });
    dz.addEventListener('drop', function (ev) {
      ev.preventDefault();
      dz.classList.remove('dragover');
      var f = ev.dataTransfer && ev.dataTransfer.files && ev.dataTransfer.files[0];
      if (f) uploadImportFile(f);
    });
    dz.addEventListener('keydown', function (ev) {
      if (ev.key === 'Enter' || ev.key === ' ') {
        ev.preventDefault();
        triggerImportPicker();
      }
    });
  })();

  function setMemoryProviderFilter(prov) {
    memProviderFilter = prov || '';
    document.querySelectorAll('.filter-pill').forEach(function (btn) {
      btn.classList.toggle('active', (btn.dataset.provider || '') === memProviderFilter);
    });
    loadMemoryArchive();
  }

  function onMemorySearchInput() {
    if (memSearchTimer) clearTimeout(memSearchTimer);
    memSearchTimer = setTimeout(loadMemoryArchive, 180);
  }

  function setArchiveEmpty(listEl, msg) {
    if (!listEl) return;
    var empty = document.createElement('div');
    empty.className = 'archive-empty';
    empty.textContent = msg;
    listEl.replaceChildren(empty);
  }

  function loadMemoryArchive() {
    var listEl = qs('memThreadList');
    if (!listEl) return;
    var q = (qs('memSearchInput').value || '').trim();
    if (q) {
      var sUrl = '/api/memory/search?q=' + encodeURIComponent(q) + '&provider=' + encodeURIComponent(memProviderFilter) + '&limit=25';
      apiFetch(sUrl)
        .then(function (r) { return r.json(); })
        .then(function (res) {
          var results = (res && Array.isArray(res.results)) ? res.results : [];
          renderArchiveItems(results, true);
        })
        .catch(function () {
          setArchiveEmpty(listEl, 'Search failed.');
        });
      return;
    }

    var tUrl = '/api/memory/threads?provider=' + encodeURIComponent(memProviderFilter) + '&limit=30';
    apiFetch(tUrl)
      .then(function (r) { return r.json(); })
      .then(function (res) {
        var threads = (res && Array.isArray(res.threads)) ? res.threads : [];
        renderArchiveItems(threads, false);
      })
      .catch(function () {
        setArchiveEmpty(listEl, 'Could not load threads.');
      });
  }

  function renderArchiveItems(items, isSearchMode) {
    var listEl = qs('memThreadList');
    if (!items.length) {
      setArchiveEmpty(
        listEl,
        isSearchMode ? 'No matching conversations found.' : 'No synced external conversations yet.'
      );
      return;
    }

    listEl.replaceChildren();
    items.forEach(function (item) {
      var wrap = document.createElement('div');
      wrap.className = 'archive-item';

      var dbId = isSearchMode ? item.db_thread_id : item.id;
      var dateStr = isSearchMode
        ? (item.date || '')
        : String(item.updated_at || item.created_at || '').slice(0, 10);
      var countMeta = isSearchMode
        ? dateStr
        : (Number(item.message_count || 0) + ' msgs' + (dateStr ? ' · ' + dateStr : ''));

      var rowEl = document.createElement('div');
      rowEl.className = 'archive-row';

      var rowLeft = document.createElement('div');
      rowLeft.className = 'archive-row-left';
      var provSpan = document.createElement('span');
      provSpan.className = 'provider-tag';
      provSpan.textContent = String(item.provider || 'other');
      var titleSpan = document.createElement('span');
      titleSpan.className = 'archive-title';
      titleSpan.textContent = String(item.title || 'Untitled');
      rowLeft.appendChild(provSpan);
      rowLeft.appendChild(titleSpan);

      var rowRight = document.createElement('div');
      rowRight.className = 'archive-row-right';
      var metaSpan = document.createElement('span');
      metaSpan.className = 'archive-meta';
      metaSpan.textContent = String(countMeta || '');
      rowRight.appendChild(metaSpan);

      if (dbId) {
        var delBtn = document.createElement('button');
        delBtn.className = 'btn-ghost-danger';
        delBtn.type = 'button';
        delBtn.textContent = 'Delete';
        delBtn.addEventListener('click', function (ev) {
          ev.stopPropagation();
          deleteExternalThread(dbId);
        });
        rowRight.appendChild(delBtn);
      }

      rowEl.appendChild(rowLeft);
      rowEl.appendChild(rowRight);
      rowEl.addEventListener('click', function (ev) {
        if (ev.target && ev.target.closest && ev.target.closest('.btn-ghost-danger')) return;
        wrap.classList.toggle('open');
      });

      var previewEl = document.createElement('div');
      previewEl.className = 'archive-preview';
      if (isSearchMode) {
        var matchTurn = document.createElement('div');
        matchTurn.className = 'preview-turn';
        var matchRole = document.createElement('span');
        matchRole.className = 'preview-role';
        matchRole.textContent = 'match';
        matchTurn.appendChild(matchRole);
        matchTurn.appendChild(document.createTextNode(String(item.snippet || '')));
        previewEl.appendChild(matchTurn);
      } else {
        var msgs = Array.isArray(item.preview_messages) ? item.preview_messages : [];
        if (msgs.length) {
          msgs.forEach(function (m) {
            var pTurn = document.createElement('div');
            pTurn.className = 'preview-turn';
            var pRole = document.createElement('span');
            pRole.className = 'preview-role';
            pRole.textContent = String(m.role || '');
            pTurn.appendChild(pRole);
            pTurn.appendChild(document.createTextNode(String(m.content || '')));
            previewEl.appendChild(pTurn);
          });
        } else {
          var noPrev = document.createElement('div');
          noPrev.className = 'preview-turn';
          noPrev.textContent = 'No message preview available.';
          previewEl.appendChild(noPrev);
        }
      }

      wrap.appendChild(rowEl);
      wrap.appendChild(previewEl);
      listEl.appendChild(wrap);
    });
  }

  function deleteExternalThread(threadId) {
    apiFetch('/api/memory/threads/' + encodeURIComponent(threadId), { method: 'DELETE' })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (res && res.ok) refreshMemoryWorkspace();
      })
      .catch(function () {});
  }

  // ── Settings & First-Run Onboarding ──────────────────────────
  var wizMode = 'cloud';
  var setDefaultModeVal = 'cloud';
  var pendingClearSecrets = [];
  var initialPluginsSnapshot = '';
  var resetArmed = false;
  var detectedCameras = [];
  var detectedMicrophones = [];
  var docSearchFolders = [];

  function setInlineMsg(id, text, cls) {
    var el = qs(id);
    if (!el) return;
    el.textContent = text || '';
    el.className = 'inline-msg ' + (cls || '');
  }

  function populateModelSelect(selectEl, models, selected) {
    if (!selectEl) return;
    selectEl.replaceChildren();
    var list = Array.isArray(models) ? models.slice() : [];
    if (selected && list.indexOf(selected) === -1) list.unshift(selected);
    if (!list.length) list.push(selected || 'qwen3.5:4b');
    list.forEach(function (m) {
      var opt = document.createElement('option');
      opt.value = m;
      opt.textContent = m;
      selectEl.appendChild(opt);
    });
    var customOpt = document.createElement('option');
    customOpt.value = '__custom__';
    customOpt.textContent = 'Custom model...';
    selectEl.appendChild(customOpt);
    selectEl.value = selected || list[0];
  }

  function updateOllamaStatusUi(installed, modelNames) {
    var statusEl = qs('ollamaModelsStatus');
    var hintEl = qs('ollamaPullHint');
    var hasModels = Array.isArray(modelNames) && modelNames.length > 0;
    if (statusEl) {
      if (installed && hasModels) {
        statusEl.textContent = modelNames.length + ' model(s) ready';
        statusEl.className = 'status-chip ok';
      } else if (installed) {
        statusEl.textContent = 'Running (0 models)';
        statusEl.className = 'status-chip';
      } else {
        statusEl.textContent = 'Ollama offline';
        statusEl.className = 'status-chip';
      }
    }
    if (hintEl) {
      hintEl.classList.toggle('hidden', Boolean(installed && hasModels));
    }
  }

  function refreshOllamaModels() {
    var statusEl = qs('ollamaModelsStatus');
    if (statusEl) statusEl.textContent = 'Checking Ollama...';
    apiFetch('/api/ollama/models')
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (!res) return;
        var names = Array.isArray(res.model_names) ? res.model_names : [];
        var curCustom = qs('setOllamaCustom') ? qs('setOllamaCustom').value.trim() : '';
        var selected = res.selected || curCustom || (names.length ? names[0] : 'qwen3.5:4b');
        if (names.length && (!curCustom || (curCustom === 'qwen3.5:4b' && names.indexOf('qwen3.5:4b') === -1))) {
          selected = res.selected && names.indexOf(res.selected) !== -1 ? res.selected : names[0];
          if (qs('setOllamaCustom')) qs('setOllamaCustom').value = selected;
        }
        populateModelSelect(qs('setOllamaSelect'), names, selected);
        populateModelSelect(qs('wizOllamaSelect'), names, selected);
        updateOllamaStatusUi(Boolean(res.installed), names);
      })
      .catch(function () {
        updateOllamaStatusUi(false, []);
      });
  }

  function populateMicSelect(mics, selectedName) {
    var sel = qs('setMicSelect');
    if (!sel) return;
    sel.replaceChildren();
    var defOpt = document.createElement('option');
    defOpt.value = '';
    defOpt.textContent = 'System Default';
    sel.appendChild(defOpt);

    var foundSelected = !selectedName;
    (Array.isArray(mics) ? mics : []).forEach(function (m) {
      var opt = document.createElement('option');
      opt.value = m.name;
      opt.textContent = m.name + (m.hostapi ? ' (' + m.hostapi + ')' : '');
      sel.appendChild(opt);
      if (selectedName && m.name === selectedName) foundSelected = true;
    });
    if (selectedName && !foundSelected) {
      var missingOpt = document.createElement('option');
      missingOpt.value = selectedName;
      missingOpt.textContent = selectedName + ' (disconnected)';
      sel.appendChild(missingOpt);
    }
    sel.value = selectedName || '';
  }

  function refreshHardwareMicrophones(overrideSelected) {
    apiFetch('/api/hardware/microphones')
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (!res || !res.ok) return;
        detectedMicrophones = Array.isArray(res.microphones) ? res.microphones.slice() : [];
        var sel = overrideSelected !== undefined ? overrideSelected : (res.selected || '');
        populateMicSelect(detectedMicrophones, sel);
      })
      .catch(function () {});
  }

  function populateCameraSelect(cams, selectedName) {
    var sel = qs('setGestureCamSelect');
    var notice = qs('noCameraNotice');
    if (!sel) return;
    detectedCameras = Array.isArray(cams) ? cams.slice() : [];
    sel.replaceChildren();

    var autoOpt = document.createElement('option');
    autoOpt.value = '';
    autoOpt.textContent = detectedCameras.length ? 'Auto-detect camera' : 'No camera detected';
    sel.appendChild(autoOpt);

    var found = !selectedName;
    detectedCameras.forEach(function (c) {
      var opt = document.createElement('option');
      opt.value = c.name;
      opt.textContent = c.name + ' (#' + Number(c.index || 0) + ')';
      sel.appendChild(opt);
      if (selectedName && c.name === selectedName) found = true;
    });
    if (selectedName && !found) {
      var disOpt = document.createElement('option');
      disOpt.value = selectedName;
      disOpt.textContent = selectedName + ' (disconnected)';
      sel.appendChild(disOpt);
    }
    sel.value = selectedName || '';
    if (notice) notice.classList.toggle('hidden', detectedCameras.length > 0);
  }

  function refreshHardwareCameras(overrideSelected, forceRefresh) {
    var url = forceRefresh ? '/api/hardware/cameras?refresh=1' : '/api/hardware/cameras';
    apiFetch(url)
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (!res || !res.ok) return;
        var selObj = res.selected || {};
        var wantName = overrideSelected !== undefined ? overrideSelected : (selObj.name || '');
        populateCameraSelect(res.cameras || [], wantName);
      })
      .catch(function () {});
  }

  function renderDocFolders() {
    var listEl = qs('docFoldersList');
    if (!listEl) return;
    listEl.replaceChildren();
    if (!docSearchFolders.length) {
      var empty = document.createElement('div');
      empty.className = 'folder-empty';
      empty.textContent = 'No custom folders added. Uses Windows Recent & Search Index.';
      listEl.appendChild(empty);
      return;
    }
    docSearchFolders.forEach(function (folderPath, idx) {
      var row = document.createElement('div');
      row.className = 'folder-item';
      var span = document.createElement('span');
      span.className = 'folder-path';
      span.textContent = folderPath;
      var btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'btn-ghost-danger';
      btn.textContent = 'Remove';
      btn.addEventListener('click', function () {
        docSearchFolders.splice(idx, 1);
        renderDocFolders();
      });
      row.appendChild(span);
      row.appendChild(btn);
      listEl.appendChild(row);
    });
  }

  function addDocFolder() {
    var inp = qs('docFolderInput');
    if (!inp) return;
    var val = (inp.value || '').trim();
    if (!val) return;
    var exists = docSearchFolders.some(function (f) { return f.toLowerCase() === val.toLowerCase(); });
    if (!exists) {
      docSearchFolders.push(val);
      renderDocFolders();
    }
    inp.value = '';
  }

  function toggleGestureMode() {
    var mPill = qs('mGestureModePill');
    var cur = (mPill && mPill.dataset.currentMode) || 'desktop';
    var nextMode = cur === 'media' ? 'desktop' : 'media';
    return apiFetch('/api/gestures/mode', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ mode: nextMode })
    }).catch(function () {});
  }

  function updateOnshapeVisibility() {
    var enabled = Boolean(qs('setEnableOnshape') && qs('setEnableOnshape').checked);
    var wrap = qs('onshapeKeysWrap');
    if (wrap) wrap.classList.toggle('hidden', !enabled);
    var cadOpt = qs('optGestureModeCad');
    if (cadOpt) {
      cadOpt.hidden = !enabled;
      cadOpt.disabled = !enabled;
    }
    var gModeSel = qs('setGestureMode');
    if (!enabled && gModeSel && gModeSel.value === 'cad') {
      gModeSel.value = 'desktop';
    }
    var pCad = qs('plug_cad_api');
    if (pCad && pCad.checked !== enabled) {
      pCad.checked = enabled;
      markRestartNote();
    }
  }

  function syncGesturesToggle(fromPlugin) {
    var gMain = qs('setGesturesEnabled');
    var gPlug = qs('plug_gestures');
    if (!gMain || !gPlug) return;
    if (fromPlugin) {
      gMain.checked = gPlug.checked;
    } else {
      gPlug.checked = gMain.checked;
      markRestartNote();
    }
  }

  function syncCustomModelInput() {
    var sel = qs('setOllamaSelect').value;
    var inp = qs('setOllamaCustom');
    if (sel !== '__custom__') inp.value = sel;
  }

  function setWizMode(m) {
    wizMode = m === 'local' ? 'local' : 'cloud';
    qs('wizModeCloud').classList.toggle('active', wizMode === 'cloud');
    qs('wizModeLocal').classList.toggle('active', wizMode === 'local');
    qs('wizCloudPane').classList.toggle('hidden', wizMode !== 'cloud');
    qs('wizLocalPane').classList.toggle('hidden', wizMode !== 'local');
    setInlineMsg('wizTestMsg', '', '');
  }

  function setDefaultMode(m) {
    setDefaultModeVal = m === 'local' ? 'local' : 'cloud';
    qs('setModeCloud').classList.toggle('active', setDefaultModeVal === 'cloud');
    qs('setModeLocal').classList.toggle('active', setDefaultModeVal === 'local');
  }

  function switchSettingsPane(pane) {
    var map = { general: 'General', keys: 'Keys', voice: 'Voice', gestures: 'Gestures', data: 'Data' };
    Object.keys(map).forEach(function (k) {
      var el = qs('setPane' + map[k]);
      if (el) el.classList.toggle('active', k === pane);
    });
    document.querySelectorAll('.set-nav-btn').forEach(function (btn) {
      btn.classList.toggle('active', btn.dataset.pane === pane);
    });
  }

  function collectPlugins() {
    return {
      doc_search: Boolean(qs('plug_doc_search').checked),
      procedures: Boolean(qs('plug_procedures').checked),
      cad_api: Boolean(qs('setEnableOnshape') ? qs('setEnableOnshape').checked : qs('plug_cad_api').checked),
      mcp_client: Boolean(qs('plug_mcp_client').checked),
      gestures: Boolean(qs('setGesturesEnabled') ? qs('setGesturesEnabled').checked : qs('plug_gestures').checked),
      wake_word: Boolean(qs('plug_wake_word').checked)
    };
  }

  function markRestartNote() {
    var cur = collectPlugins();
    var changed = JSON.stringify(cur) !== initialPluginsSnapshot;
    qs('restartNote').textContent = changed ? 'Restart Jarvis to apply module changes.' : '';
  }

  function applySettingsResponse(data) {
    var s = (data && data.settings) || {};
    var models = (data && data.installed_models) || [];
    var activeModel = s.local_model || s.ollama_model || 'qwen3.5:4b';

    applyTheme(s.theme_mode || 'auto', false);
    applyAccent(s.accent_color || 'mono', false);
    applyPillPosition(s.pill_position || 'top-center', false);

    qs('setUserName').value = s.user_name || '';
    qs('setUserContext').value = s.user_context || '';
    setDefaultMode(s.default_mode || 'cloud');

    var cmm = String(s.cloud_model_mode || 'auto').toLowerCase();
    currentCloudModelMode = ['auto', 'fast', 'balanced', 'deep'].indexOf(cmm) !== -1 ? cmm : 'auto';
    if (qs('setCloudModelMode')) qs('setCloudModelMode').value = currentCloudModelMode;
    if (qs('headerModelSelect')) qs('headerModelSelect').value = currentCloudModelMode;
    applyState(_currentState, _currentMuted, currentOfflineMode, currentOfflineMode ? 'local' : 'cloud', _liveCallActive);

    if (qs('setResponseStyle')) qs('setResponseStyle').value = s.response_style === 'concise' ? 'concise' : 'detailed';
    if (qs('setApiTier')) {
      var at = String(s.api_tier || 'free').toLowerCase();
      qs('setApiTier').value = ['free', 'paid', 'paid_priority'].indexOf(at) !== -1 ? at : 'free';
    }
    if (qs('setBrowserProfileMode')) {
      var bpm = String(s.browser_profile_mode || 'persistent').toLowerCase();
      qs('setBrowserProfileMode').value = ['persistent', 'isolated', 'extension'].indexOf(bpm) !== -1 ? bpm : 'persistent';
    }
    populateModelSelect(qs('setOllamaSelect'), models, activeModel);
    qs('setOllamaCustom').value = activeModel;
    if (data && data.ollama_installed !== undefined) {
      updateOllamaStatusUi(Boolean(data.ollama_installed), models);
    }

    qs('setDocRoot').value = s.doc_search_root || '';
    docSearchFolders = Array.isArray(s.doc_search_folders) ? s.doc_search_folders.slice() : [];
    renderDocFolders();

    var voices = (data && data.offline_voices) || ['alba', 'marius', 'javert', 'jean', 'fantine', 'cosette', 'eponine', 'azelma'];
    var vSel = qs('setOfflineVoice');
    vSel.replaceChildren();
    voices.forEach(function (v) {
      var o = document.createElement('option');
      o.value = v;
      o.textContent = v;
      vSel.appendChild(o);
    });
    vSel.value = s.offline_tts_voice || 'alba';
    qs('setOfflineStt').value = s.offline_stt_model || 'base.en';
    qs('setSpeakTextReplies').checked = Boolean(s.speak_offline_text_replies);
    populateMicSelect(detectedMicrophones, s.microphone_device_name || '');

    var gEnabled = Boolean(s.gestures_enabled);
    var onshapeOn = Boolean(s.enable_onshape);
    if (qs('setEnableOnshape')) qs('setEnableOnshape').checked = onshapeOn;
    var wrap = qs('onshapeKeysWrap');
    if (wrap) wrap.classList.toggle('hidden', !onshapeOn);
    var cadOpt = qs('optGestureModeCad');
    if (cadOpt) {
      cadOpt.hidden = !onshapeOn;
      cadOpt.disabled = !onshapeOn;
    }
    if (qs('setGesturesEnabled')) qs('setGesturesEnabled').checked = gEnabled;
    if (qs('setGestureSensitivity')) qs('setGestureSensitivity').value = s.gesture_sensitivity || 'balanced';
    if (qs('setGestureMode')) {
      var gm = String(s.gesture_mode || 'desktop').toLowerCase();
      qs('setGestureMode').value = (gm === 'cad' && !onshapeOn) ? 'desktop' : (gm || 'desktop');
    }
    if (qs('setGestureCursorMode')) qs('setGestureCursorMode').value = s.gesture_cursor_mode || 'relative';
    if (qs('setGestureSeekStyle')) qs('setGestureSeekStyle').value = s.gesture_media_seek_style || 'arrows';
    populateCameraSelect(detectedCameras, s.gesture_camera_name || '');

    var gOk = Boolean(data && data.has_gemini_key);
    var goOk = Boolean(data && data.has_google_oauth);
    var oOk = Boolean(data && data.has_onshape_keys);
    var hfOk = Boolean(data && data.has_hf_token);

    qs('geminiKeyStatus').textContent = gOk ? 'Encrypted in DPAPI vault' : 'Not configured';
    qs('geminiKeyStatus').className = 'status-chip ' + (gOk ? 'ok' : '');
    qs('googleOAuthStatus').textContent = goOk ? 'Encrypted in DPAPI vault' : 'Not configured';
    qs('googleOAuthStatus').className = 'status-chip ' + (goOk ? 'ok' : '');
    qs('onshapeKeyStatus').textContent = oOk ? 'Encrypted in DPAPI vault' : 'Not configured';
    qs('onshapeKeyStatus').className = 'status-chip ' + (oOk ? 'ok' : '');
    qs('hfTokenStatus').textContent = hfOk ? 'Encrypted in DPAPI vault' : 'Not configured';
    qs('hfTokenStatus').className = 'status-chip ' + (hfOk ? 'ok' : '');

    var plugs = s.enabled_plugins || {};
    ['doc_search', 'procedures', 'cad_api', 'mcp_client', 'gestures', 'wake_word'].forEach(function (k) {
      var cb = qs('plug_' + k);
      if (!cb) return;
      if (k === 'cad_api') cb.checked = onshapeOn;
      else if (k === 'gestures') cb.checked = gEnabled;
      else cb.checked = plugs[k] !== false;
    });
    initialPluginsSnapshot = JSON.stringify(collectPlugins());
    qs('restartNote').textContent = '';
    pendingClearSecrets = [];
    resetArmed = false;
    qs('factoryResetBtn').textContent = 'Factory Reset';

    qs('setGeminiKey').value = '';
    qs('setGoogleOAuth').value = '';
    qs('setOnshapeAccess').value = '';
    qs('setOnshapeSecret').value = '';
    qs('setHfToken').value = '';

    populateModelSelect(qs('wizOllamaSelect'), models, activeModel);
    if (data && data.needs_setup) {
      qs('onboardingView').classList.remove('hidden');
      if (hudMode !== 'workspace') setHudMode('workspace');
    } else {
      qs('onboardingView').classList.add('hidden');
    }
  }

  var STARTUP_GRACE_MS = 15000;
  var _startupStartMs = Date.now();
  var _hasConnectedOnce = false;
  var _settingsLoadedOnce = false;
  var _settingsRetryTimer = null;

  function isInStartupGrace() {
    return !_hasConnectedOnce && (Date.now() - _startupStartMs) < STARTUP_GRACE_MS;
  }

  function loadSettingsState() {
    if (_settingsRetryTimer) {
      clearTimeout(_settingsRetryTimer);
      _settingsRetryTimer = null;
    }
    return apiFetch('/api/settings')
      .then(function (r) {
        if (!r || !r.ok) {
          throw new Error('HTTP ' + (r ? r.status : 'error'));
        }
        return r.json();
      })
      .then(function (data) {
        _settingsLoadedOnce = true;
        applySettingsResponse(data);
      })
      .catch(function () {
        if (!_settingsLoadedOnce && (Date.now() - _startupStartMs) < STARTUP_GRACE_MS) {
          _settingsRetryTimer = setTimeout(loadSettingsState, 500);
        }
      });
  }

  function clearKey(kind, msgId) {
    if (kind === 'gemini_api_key') {
      pendingClearSecrets.push('gemini_api_key');
      qs('setGeminiKey').value = '';
      qs('geminiKeyStatus').textContent = 'Marked for removal';
      qs('geminiKeyStatus').className = 'status-chip';
    } else if (kind === 'google_oauth_json') {
      pendingClearSecrets.push('google_oauth_json', 'google_token_json');
      qs('setGoogleOAuth').value = '';
      qs('googleOAuthStatus').textContent = 'Marked for removal';
      qs('googleOAuthStatus').className = 'status-chip';
    } else if (kind === 'hf_token') {
      pendingClearSecrets.push('hf_token');
      qs('setHfToken').value = '';
      qs('hfTokenStatus').textContent = 'Marked for removal';
      qs('hfTokenStatus').className = 'status-chip';
    } else {
      pendingClearSecrets.push('onshape.access_key', 'onshape.secret_key');
      qs('setOnshapeAccess').value = '';
      qs('setOnshapeSecret').value = '';
      qs('onshapeKeyStatus').textContent = 'Marked for removal';
      qs('onshapeKeyStatus').className = 'status-chip';
    }
    setInlineMsg(msgId, 'Will remove on Save Changes.', 'warn');
  }

  function loadOAuthFile(fileInput, targetId, msgId) {
    var f = fileInput.files && fileInput.files[0];
    if (!f) return;
    var r = new FileReader();
    r.onload = function () {
      qs(targetId).value = String(r.result || '').trim();
      setInlineMsg(msgId, 'Loaded ' + f.name + ' (encrypted on save).', 'ok');
    };
    r.readAsText(f);
  }

  function _clearBrowserCaches() {
    try { localStorage.clear(); } catch (e) {}
    try { sessionStorage.clear(); } catch (e) {}
    try {
      if (window.caches && typeof caches.keys === 'function') {
        caches.keys().then(function (ks) {
          ks.forEach(function (k) { caches.delete(k); });
        }).catch(function () {});
      }
    } catch (e) {}
    var bridgePromise = Promise.resolve();
    if (window.pywebview && window.pywebview.api && typeof window.pywebview.api.clear_webview_data === 'function') {
      bridgePromise = Promise.resolve(window.pywebview.api.clear_webview_data()).catch(function () {});
    }
    return bridgePromise;
  }

  function triggerFactoryReset() {
    if (!resetArmed) {
      resetArmed = true;
      qs('factoryResetBtn').textContent = 'Confirm Wipe?';
      setInlineMsg('saveMsg', 'Click "Confirm Wipe?" again to wipe all Jarvis data and restart.', 'warn');
      return;
    }
    resetArmed = false;
    setInlineMsg('saveMsg', 'Clearing caches and scheduling factory reset...', '');
    _clearBrowserCaches()
      .then(function () {
        return apiFetch('/api/factory-reset', { method: 'POST' });
      })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (res && res.ok) {
          if (res.relaunching) {
            setInlineMsg('saveMsg', 'Factory reset scheduled — restarting cleanly...', 'ok');
          } else {
            applySettingsResponse(res);
            qs('onboardingView').classList.remove('hidden');
            switchView('chat');
          }
        } else {
          setInlineMsg('saveMsg', 'Factory reset failed.', 'err');
        }
      })
      .catch(function () { setInlineMsg('saveMsg', 'Factory reset failed.', 'err'); });
  }

  function testConn(target, inputId, msgId) {
    var body = { target: target };
    if (target === 'gemini') body.gemini_api_key = qs(inputId).value.trim();
    if (target === 'ollama') body.ollama_model = qs(inputId).value.trim();
    if (target === 'offline_voice') body.offline_tts_voice = qs(inputId).value;
    if (target === 'onshape') {
      body.onshape_access_key = qs('setOnshapeAccess').value.trim();
      body.onshape_secret_key = qs('setOnshapeSecret').value.trim();
    }
    setInlineMsg(msgId, 'Testing ' + target + '...', '');
    apiFetch('/api/settings/test', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        setInlineMsg(msgId, res.message || (res.ok ? 'OK' : 'Failed'), res.ok ? 'ok' : 'err');
      })
      .catch(function () { setInlineMsg(msgId, 'Test request failed.', 'err'); });
  }

  function finishSetup() {
    var body = {
      user_name: qs('wizName').value.trim(),
      default_mode: wizMode
    };
    if (wizMode === 'cloud') {
      var gk = qs('wizGeminiKey').value.trim();
      var go = qs('wizGoogleOAuth').value.trim();
      if (gk) body.gemini_api_key = gk;
      if (go) body.google_oauth_json = go;
    } else {
      var om = qs('wizOllamaSelect').value;
      if (om && om !== '__custom__') body.ollama_model = om;
    }
    setInlineMsg('wizTestMsg', 'Saving...', '');
    apiFetch('/api/settings', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (res.ok) {
          qs('onboardingView').classList.add('hidden');
          applySettingsResponse(res);
          switchView('chat');
        } else {
          setInlineMsg('wizTestMsg', res.error || 'Save failed.', 'err');
        }
      })
      .catch(function () { setInlineMsg('wizTestMsg', 'Failed to save setup.', 'err'); });
  }

  function saveSettingsForm() {
    var selModel = qs('setOllamaSelect').value;
    var customModel = qs('setOllamaCustom').value.trim();
    var chosenModel = (selModel === '__custom__' ? customModel : (customModel || selModel)) || 'qwen3.5:4b';

    var camName = qs('setGestureCamSelect') ? (qs('setGestureCamSelect').value || '').trim() : '';
    var matchedCam = detectedCameras.find(function (c) { return c.name === camName; }) || null;
    var enableOnshape = Boolean(qs('setEnableOnshape') && qs('setEnableOnshape').checked);
    var gesturesEnabled = Boolean(qs('setGesturesEnabled') && qs('setGesturesEnabled').checked);

    var body = {
      user_name: qs('setUserName').value.trim(),
      user_context: qs('setUserContext').value.trim(),
      default_mode: setDefaultModeVal,
      cloud_model_mode: qs('setCloudModelMode') ? (qs('setCloudModelMode').value || 'auto') : 'auto',
      api_tier: qs('setApiTier') ? (qs('setApiTier').value || 'free') : 'free',
      browser_profile_mode: qs('setBrowserProfileMode') ? (qs('setBrowserProfileMode').value || 'persistent') : 'persistent',
      response_style: qs('setResponseStyle') ? (qs('setResponseStyle').value || 'detailed') : 'detailed',
      theme_mode: themeMode,
      accent_color: accentColor,
      pill_position: pillPosition,
      local_model: chosenModel,
      ollama_model: chosenModel,
      offline_tts_voice: qs('setOfflineVoice').value || 'alba',
      offline_stt_model: qs('setOfflineStt').value || 'base.en',
      microphone_device_name: qs('setMicSelect') ? (qs('setMicSelect').value || '') : '',
      speak_offline_text_replies: Boolean(qs('setSpeakTextReplies').checked),
      enable_onshape: enableOnshape,
      gestures_enabled: gesturesEnabled,
      gesture_camera_name: camName,
      gesture_camera_index: matchedCam ? matchedCam.index : null,
      gesture_camera_backend: matchedCam ? matchedCam.backend : null,
      gesture_sensitivity: qs('setGestureSensitivity') ? (qs('setGestureSensitivity').value || 'balanced') : 'balanced',
      gesture_mode: qs('setGestureMode') ? (qs('setGestureMode').value || 'desktop') : 'desktop',
      gesture_cursor_mode: qs('setGestureCursorMode') ? (qs('setGestureCursorMode').value || 'relative') : 'relative',
      gesture_media_seek_style: qs('setGestureSeekStyle') ? (qs('setGestureSeekStyle').value || 'arrows') : 'arrows',
      doc_search_root: qs('setDocRoot').value.trim(),
      doc_search_folders: docSearchFolders.slice(),
      enabled_plugins: collectPlugins(),
      clear_secrets: pendingClearSecrets.slice()
    };
    var gk = qs('setGeminiKey').value.trim();
    var go = qs('setGoogleOAuth').value.trim();
    var ak = qs('setOnshapeAccess').value.trim();
    var sk = qs('setOnshapeSecret').value.trim();
    var hf = qs('setHfToken').value.trim();
    if (gk) body.gemini_api_key = gk;
    if (go) body.google_oauth_json = go;
    if (ak) body.onshape_access_key = ak;
    if (sk) body.onshape_secret_key = sk;
    if (hf) body.hf_token = hf;

    setInlineMsg('saveMsg', 'Saving...', '');
    apiFetch('/api/settings', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (res.ok) {
          applySettingsResponse(res);
          if (res.gesture_error) {
            setInlineMsg('saveMsg', res.gesture_error, 'err');
          } else {
            setInlineMsg(
              'saveMsg',
              res.restart_required ? 'Saved (restart Jarvis to apply module changes).' : 'Settings saved.',
              res.restart_required ? 'warn' : 'ok'
            );
          }
        } else {
          setInlineMsg('saveMsg', res.error || 'Failed to save settings.', 'err');
        }
      })
      .catch(function () { setInlineMsg('saveMsg', 'Failed to save settings.', 'err'); });
  }

  // ── Keyboard Shortcuts (Ctrl+K, Escape, Ctrl+B, Ctrl+I, Ctrl+,, F11) ──
  document.addEventListener('keydown', function (ev) {
    var ctrl = ev.ctrlKey || ev.metaKey;
    if (ctrl && ev.key.toLowerCase() === 'k') {
      ev.preventDefault();
      if (hudMode === 'pill') {
        setHudMode('drawer');
      } else if (hudMode === 'drawer') {
        setHudMode('pill');
      } else {
        setHudMode('drawer');
      }
      return;
    }
    if (ctrl && ev.key.toLowerCase() === 'b' && hudMode === 'workspace') {
      ev.preventDefault();
      toggleSidebar();
      return;
    }
    if (ctrl && ev.key.toLowerCase() === 'i' && hudMode === 'workspace') {
      ev.preventDefault();
      toggleInspector();
      return;
    }
    if (ctrl && ev.key === ',') {
      ev.preventDefault();
      if (hudMode !== 'workspace') setHudMode('workspace');
      switchView('settings');
      return;
    }
    if (ev.key === 'F11') {
      ev.preventDefault();
      toggleFullscreen();
      return;
    }
    if (ev.key === 'Escape') {
      if (_activeApproval) {
        submitApprovalDecision(false, 'user_denied_esc');
      } else if (hudMode === 'workspace' && inspectorOpen) {
        toggleInspector(false);
      } else if (hudMode === 'workspace') {
        setHudMode('drawer');
      } else if (hudMode === 'drawer') {
        setHudMode('pill');
      }
    }
  });

  // ── Permission Broker Approval Queue UI ──────────────────────
  var _approvalQueue = [];
  var _activeApproval = null;
  var _approvalCountdownTimer = null;

  function _clearApprovalTimer() {
    if (_approvalCountdownTimer) {
      clearInterval(_approvalCountdownTimer);
      _approvalCountdownTimer = null;
    }
  }

  function _renderApprovalQuestion(questionText, targetText) {
    var qEl = qs('approvalQuestion');
    if (!qEl) return;
    var qStr = String(questionText || '');
    var tStr = String(targetText || '').trim();
    qEl.textContent = '';

    if (tStr) {
      var idx = qStr.indexOf(tStr);
      if (idx !== -1) {
        if (idx > 0) qEl.appendChild(document.createTextNode(qStr.slice(0, idx)));
        var mark = document.createElement('mark');
        mark.className = 'approval-target';
        mark.textContent = tStr;
        qEl.appendChild(mark);
        var rest = qStr.slice(idx + tStr.length);
        if (rest) qEl.appendChild(document.createTextNode(rest));
        return;
      }
    }
    qEl.textContent = qStr;
  }

  function _updateQueueBadge() {
    var qBadge = qs('approvalQueueBadge');
    if (!qBadge) return;
    if (_approvalQueue.length > 0) {
      qBadge.textContent = '+' + _approvalQueue.length + ' queued';
      qBadge.classList.remove('hidden');
    } else {
      qBadge.classList.add('hidden');
    }
  }

  function _showNextApproval() {
    _clearApprovalTimer();
    var backdrop = qs('approvalBackdrop');
    if (!_approvalQueue.length) {
      _activeApproval = null;
      _updateQueueBadge();
      if (backdrop) backdrop.classList.add('hidden');
      if (hudMode === 'drawer') renderDrawerBody();
      applyState(_currentState, _currentMuted, currentOfflineMode, currentOfflineMode ? 'local' : 'cloud', _liveCallActive);
      return;
    }

    var req = _approvalQueue.shift();
    _activeApproval = req;
    _updateQueueBadge();

    // Auto-open Quick Drawer from Pill so approval prompt is immediately actionable
    if (hudMode === 'pill') {
      setHudMode('drawer');
    }

    var isHighRisk = String(req.tier || '').toUpperCase() === 'HIGH_RISK';
    var card = qs('approvalCard');
    var badge = qs('approvalTierBadge');
    var toolEl = qs('approvalToolName');
    var argsEl = qs('approvalRawArgs');
    var timerEl = qs('approvalTimerText');
    var barEl = qs('approvalCountdownBar');

    if (card) {
      card.classList.toggle('tier-high-risk', isHighRisk);
      card.classList.toggle('tier-confirm', !isHighRisk);
    }
    if (badge) {
      badge.textContent = isHighRisk ? 'HIGH_RISK' : 'CONFIRM';
      badge.className = 'approval-badge ' + (isHighRisk ? 'high-risk' : 'confirm');
    }
    if (toolEl) toolEl.textContent = String(req.tool_name || 'unknown');
    if (argsEl) argsEl.textContent = String(req.raw_args || '{}');

    _renderApprovalQuestion(req.question, req.target);

    var totalSec = Math.max(1, Number(req.timeout_sec || 60));
    var totalMs = totalSec * 1000;
    var deadlineMs = Date.now() + totalMs;

    function tickCountdown() {
      var remMs = Math.max(0, deadlineMs - Date.now());
      var remSec = Math.ceil(remMs / 1000);
      var pct = Math.max(0, Math.min(100, (remMs / totalMs) * 100));
      if (timerEl) timerEl.textContent = remSec + 's';
      if (barEl) barEl.style.width = pct.toFixed(1) + '%';
      var dTimer = qs('drawerApprovalTimer');
      var dBar = qs('drawerApprovalBar');
      if (dTimer) dTimer.textContent = remSec + 's';
      if (dBar) dBar.style.width = pct.toFixed(1) + '%';
      if (remMs <= 0) {
        submitApprovalDecision(false, 'client_timeout');
      }
    }

    tickCountdown();
    _approvalCountdownTimer = setInterval(tickCountdown, 100);

    if (backdrop) backdrop.classList.remove('hidden');
    if (hudMode === 'drawer') renderDrawerBody();
    applyState(_currentState, _currentMuted, currentOfflineMode, currentOfflineMode ? 'local' : 'cloud', _liveCallActive);

    var denyBtn = qs('approvalDenyBtn');
    if (denyBtn && typeof document.hasFocus === 'function' && document.hasFocus()) {
      setTimeout(function () {
        if (document.hasFocus()) {
          try { denyBtn.focus({ preventScroll: true }); } catch (e) {}
        }
      }, 15);
    }
  }

  function handleApprovalResolved(msg) {
    if (!msg || !msg.request_id) return;
    var reqId = String(msg.request_id);
    if (_activeApproval && _activeApproval.request_id === reqId) {
      _activeApproval = null;
      _clearApprovalTimer();
      var src = msg.source ? (' via ' + String(msg.source)) : '';
      var outcome = msg.approved ? 'Approved' : 'Cancelled';
      addLogLine('Permission', outcome + ' ' + String(msg.tool_name || '') + src);
      _showNextApproval();
      return;
    }
    for (var i = _approvalQueue.length - 1; i >= 0; i--) {
      if (_approvalQueue[i].request_id === reqId) {
        _approvalQueue.splice(i, 1);
      }
    }
    _updateQueueBadge();
  }

  function enqueueApprovalRequest(req) {
    if (!req || !req.request_id) return;
    if (_activeApproval && _activeApproval.request_id === req.request_id) return;
    for (var i = 0; i < _approvalQueue.length; i++) {
      if (_approvalQueue[i].request_id === req.request_id) return;
    }
    _approvalQueue.push(req);
    if (!_activeApproval) {
      _showNextApproval();
    } else {
      _updateQueueBadge();
    }
  }

  function submitApprovalDecision(approved) {
    if (!_activeApproval) return;
    var req = _activeApproval;
    _activeApproval = null;
    _clearApprovalTimer();

    if (ws && ws.readyState === 1) {
      try {
        ws.send(JSON.stringify({
          type: 'approval_response',
          request_id: req.request_id,
          approved: Boolean(approved)
        }));
      } catch (e) {}
    }

    addLogLine(
      'Permission',
      (approved ? 'Approved ' : 'Denied ') + String(req.tool_name || '') + ' (' + String(req.tier || '') + ')'
    );
    _showNextApproval();
  }

  function clearApprovalQueueOnDisconnect() {
    _approvalQueue = [];
    _activeApproval = null;
    _clearApprovalTimer();
    var backdrop = qs('approvalBackdrop');
    if (backdrop) backdrop.classList.add('hidden');
  }

  // ── WebSocket Connection ─────────────────────────────────────
  var banner = qs('banner');
  var bannerText = qs('bannerText');
  var ws = null;
  var backoff = 500;
  var MAX_BACKOFF = 5000;
  var reconnectTimer = null;
  var wsPingTimer = null;
  var wsAuthed = false;

  function _clearWsPing() {
    if (wsPingTimer) {
      clearInterval(wsPingTimer);
      wsPingTimer = null;
    }
  }

  function connect() {
    if (reconnectTimer) {
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
    _clearWsPing();
    wsAuthed = false;

    if (ws) {
      ws.onclose = ws.onerror = null;
      try { ws.close(); } catch (e) {}
      ws = null;
    }

    resolveSessionToken().then(function (tok) {
      var proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
      var sock = new WebSocket(proto + '//' + location.host + '/ws/telemetry');
      ws = sock;

      sock.onopen = function () {
        if (tok) {
          try {
            sock.send(JSON.stringify({ type: 'auth', token: tok }));
          } catch (e) {}
        }
        _clearWsPing();
        wsPingTimer = setInterval(function () {
          if (sock.readyState === 1 && wsAuthed) {
            try {
              sock.send(JSON.stringify({ type: 'ping' }));
            } catch (e) {}
          }
        }, 20000);
      };

      sock.onmessage = function (ev) {
        try {
          var msg = JSON.parse(ev.data);
          if (!wsAuthed) {
            wsAuthed = true;
            _hasConnectedOnce = true;
            backoff = 500;
            if (banner) banner.classList.remove('visible');
          }
          if (msg.type === 'pong') {
            return;
          } else if (msg.type === 'telemetry') {
            applyTelemetry(msg.data);
          } else if (msg.type === 'state') {
            applyState(msg.state, msg.muted, currentOfflineMode, currentOfflineMode ? 'local' : 'cloud');
          } else if (msg.type === 'logs_init' && Array.isArray(msg.logs)) {
            if (streamEl) streamEl.textContent = '';
            msg.logs.slice(-60).forEach(function (line) {
              var p = parseLogLine(line);
              addLogLine(p.rawSource, p.text);
            });
          } else if (msg.type === 'chat_updated') {
            loadChatSessions({ autoSelectLatest: false });
          } else if (msg.type === 'log' && msg.line) {
            processIncomingLog(msg.line, false);
          } else if (msg.type === 'tool_event') {
            addOrUpdateToolRow(msg.tool, msg.status, msg.duration_ms);
          } else if (msg.type === 'approval_request') {
            enqueueApprovalRequest(msg);
          } else if (msg.type === 'approval_resolved') {
            handleApprovalResolved(msg);
          } else if (msg.type === 'cloud_reply' && msg.text) {
            var badgeLbl = msg.model_label || formatModelBadge(msg.model_used);
            if (msg.source === 'task_engine' && msg.task_id) {
              var dedupKey = String(msg.task_id) + ':' + (msg.is_error ? 'err' : 'ok');
              if (_renderedTaskReplyIds[dedupKey]) return;
              _renderedTaskReplyIds[dedupKey] = true;
              if (msg.session_id && activeChatSessionId && String(msg.session_id) !== String(activeChatSessionId)) {
                loadChatSessions({ autoSelectLatest: false });
                return;
              }
              addLogLine('TaskEngine', msg.text);
              finalizeAssistantTurn('TaskEngine', msg.text, Boolean(msg.is_error), '', badgeLbl || 'TaskEngine');
              return;
            }
            addLogLine('Jarvis', (badgeLbl ? '[' + badgeLbl + '] ' : '') + msg.text);
            finalizeAssistantTurn('Jarvis', msg.text, Boolean(msg.is_error), '', badgeLbl);
          } else if (msg.type === 'local_reply' && msg.text) {
            finalizeAssistantTurn('Local · Qwen', msg.text, false, '', 'Local · Qwen');
          } else if (msg.type === 'gesture_mode_changed' && msg.mode) {
            var newGm = String(msg.mode).toLowerCase();
            var newLbl = newGm === 'media' ? 'Media' : (newGm === 'cad' ? 'CAD' : 'Desktop');
            var mPillEv = qs('mGestureModePill');
            if (mPillEv) {
              mPillEv.dataset.currentMode = newGm;
              mPillEv.textContent = newGm === 'media' ? 'Switch Desktop' : 'Switch Media';
            }
            if (qs('mGestures') && qs('mGestures').classList.contains('on')) {
              qs('mGestures').textContent = 'Active · ' + newLbl;
            }
            if (qs('setGestureMode')) qs('setGestureMode').value = newGm;
          } else if (msg.type === 'task_event' && msg.event && msg.event.task_id) {
            var tev = msg.event;
            if (tev.type === 'approval_required') {
              if (!_selectedTaskId || _selectedTaskId !== tev.task_id) {
                selectTask(tev.task_id, true);
              } else {
                _pendingTaskApproval = tev;
                _renderActiveTask();
              }
              _updateTaskNavBadge();
              showToast('Approval required: ' + String(tev.tool || 'action'));
            } else if (tev.type === 'done' || tev.type === 'error' || tev.type === 'approval_resolved') {
              if (_selectedTaskId === tev.task_id && tev.type === 'approval_resolved') {
                _pendingTaskApproval = null;
                _renderActiveTask();
              }
              loadTasksList();
            }
          }
        } catch (e) {}
      };

      sock.onerror = function () {
        if (!isInStartupGrace()) {
          addLogLine('WebSocket', 'Connection error on /ws/telemetry');
        }
        try { sock.close(); } catch (e) {}
      };

      sock.onclose = function (ev) {
        _clearWsPing();
        clearApprovalQueueOnDisconnect();
        wsAuthed = false;
        var inGrace = isInStartupGrace();
        var code = (ev && ev.code != null) ? ev.code : 1006;
        var reason = (ev && ev.reason) ? (' ' + ev.reason) : '';
        var waitSec = (backoff / 1000).toFixed(1);
        if (inGrace) {
          if (banner) banner.classList.remove('visible');
        } else {
          addLogLine('WebSocket', 'Disconnected (code=' + code + reason + ') — retry in ' + waitSec + 's');
          if (banner) banner.classList.add('visible');
          if (bannerText) bannerText.textContent = 'Backend offline (WS ' + code + ') — reconnecting in ' + waitSec + 's...';
        }
        if (!reconnectTimer) {
          var delay = inGrace ? 500 : backoff;
          if (!inGrace) {
            backoff = Math.min(backoff * 2, MAX_BACKOFF);
          }
          reconnectTimer = setTimeout(function () {
            reconnectTimer = null;
            connect();
            if (!_settingsLoadedOnce || !inGrace) {
              loadSettingsState();
            }
          }, delay);
        }
      };
    });
  }

  // ── Frameless Bottom-Right Resize Grip ───────────────────────
  function wireResizeGrip() {
    var grip = qs('resizeHandleSe');
    if (!grip) return;
    var resizing = false;
    var startX = 0;
    var startY = 0;
    var startW = 0;
    var startH = 0;
    var rafId = 0;
    var pendingW = 0;
    var pendingH = 0;

    grip.addEventListener('mousedown', function (ev) {
      if (hudMode !== 'workspace') return;
      ev.preventDefault();
      resizing = true;
      startX = ev.screenX;
      startY = ev.screenY;
      startW = window.innerWidth;
      startH = window.innerHeight;
    });

    window.addEventListener('mousemove', function (ev) {
      if (!resizing) return;
      pendingW = Math.max(920, startW + (ev.screenX - startX));
      pendingH = Math.max(620, startH + (ev.screenY - startY));
      if (!rafId) {
        rafId = window.requestAnimationFrame(function () {
          rafId = 0;
          if (window.pywebview && window.pywebview.api && typeof window.pywebview.api.resize_window === 'function') {
            window.pywebview.api.resize_window(pendingW, pendingH).catch(function () {});
          }
        });
      }
    });

    window.addEventListener('mouseup', function () {
      resizing = false;
    });
  }

  // ── CSP-Safe DOM Event Bindings ──────────────────────────────
  function onClick(el, fn) {
    if (el) el.addEventListener('click', fn);
  }

  function bindUiEvents() {
    // Mode 1: Ambient Pill
    var pillGrip = qs('pillDragHandle');
    if (pillGrip) {
      pillGrip.addEventListener('dblclick', function () {
        if (window.pywebview && window.pywebview.api && typeof window.pywebview.api.recenter_pill === 'function') {
          window.pywebview.api.recenter_pill().then(function () {
            showToast('Pill recentered');
          }).catch(function () {});
        }
      });
    }
    onClick(qs('pillVoiceBtn'), function () { action('wake_or_sleep'); });
    onClick(qs('pillTriggerBtn'), function () { setHudMode('drawer'); });
    onClick(qs('pillExpandBtn'), function () { setHudMode('workspace'); });

    // Mode 2: Quick Drawer
    onClick(qs('drawerToPillBtn'), function () { setHudMode('pill'); });
    onClick(qs('drawerTopExpandBtn'), function () { setHudMode('workspace'); });
    onClick(qs('drawerContinueBtn'), function () {
      setHudMode('workspace');
      switchView('chat');
    });
    onClick(qs('drawerCommandsBtn'), function () {
      _lastDrawerCard = null;
      var dInp = qs('drawerInput');
      if (dInp) {
        dInp.value = '';
        dInp.focus();
      }
      renderDrawerBody();
    });
    onClick(qs('drawerMicBtn'), function () { action('wake_or_sleep'); });
    onClick(qs('drawerStopBtn'), cancelInFlightRequest);

    var dForm = qs('drawerForm');
    if (dForm) {
      dForm.addEventListener('submit', function (ev) {
        ev.preventDefault();
        var dInp = qs('drawerInput');
        var val = dInp ? dInp.value.trim() : '';
        if (!val) {
          var matches = SLASH_COMMANDS;
          if (matches[_slashSelectedIdx]) runSlashCommand(matches[_slashSelectedIdx].cmd);
          return;
        }
        if (dInp) dInp.value = '';
        sendPromptText(val, true);
      });
    }
    var dInput = qs('drawerInput');
    if (dInput) {
      dInput.addEventListener('input', function () {
        _slashSelectedIdx = 0;
        renderDrawerBody();
      });
      dInput.addEventListener('keydown', function (ev) {
        var val = dInput.value.trim().toLowerCase();
        if (!val || val.indexOf('/') === 0) {
          var matches = SLASH_COMMANDS.filter(function (c) {
            return !val || c.cmd.indexOf(val) !== -1 || c.title.toLowerCase().indexOf(val.slice(1)) !== -1;
          });
          if (ev.key === 'ArrowDown' && matches.length) {
            ev.preventDefault();
            _slashSelectedIdx = (_slashSelectedIdx + 1) % matches.length;
            renderDrawerBody();
          } else if (ev.key === 'ArrowUp' && matches.length) {
            ev.preventDefault();
            _slashSelectedIdx = (_slashSelectedIdx - 1 + matches.length) % matches.length;
            renderDrawerBody();
          }
        }
      });
    }

    // Mode 3: Custom Frameless Title Bar Controls
    onClick(qs('collapseSidebarBtn'), toggleSidebar);
    onClick(qs('collapseToPillBtn'), function () { setHudMode('pill'); });
    onClick(qs('winMinimizeBtn'), function () {
      if (window.pywebview && window.pywebview.api && typeof window.pywebview.api.minimize_window === 'function') {
        window.pywebview.api.minimize_window().catch(function () {});
      }
    });
    onClick(qs('winMaximizeBtn'), function () {
      if (window.pywebview && window.pywebview.api && typeof window.pywebview.api.toggle_maximize === 'function') {
        window.pywebview.api.toggle_maximize().catch(function () {});
      }
    });
    onClick(qs('winCloseBtn'), function () {
      if (window.pywebview && window.pywebview.api && typeof window.pywebview.api.close_to_tray === 'function') {
        window.pywebview.api.close_to_tray().catch(function () {});
      }
    });
    var tbDrag = qs('titlebarDragBrand');
    if (tbDrag) {
      tbDrag.addEventListener('dblclick', function () {
        if (window.pywebview && window.pywebview.api && typeof window.pywebview.api.toggle_maximize === 'function') {
          window.pywebview.api.toggle_maximize().catch(function () {});
        }
      });
    }

    // Inspector & Theme Cycle
    onClick(qs('sidebarInspectorBtn'), function () { toggleInspector(); });
    onClick(qs('closeInspectorBtn'), function () { toggleInspector(false); });
    onClick(qs('sidebarThemeToggleBtn'), cycleTheme);

    document.querySelectorAll('.nav-item[data-view]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        switchView(btn.dataset.view);
      });
    });

    onClick(qs('brainCloudBtn'), function () { setBrainMode('cloud'); });
    onClick(qs('brainLocalBtn'), function () { setBrainMode('local'); });

    var headerModelSel = qs('headerModelSelect');
    if (headerModelSel) {
      headerModelSel.addEventListener('change', function () {
        var nextMode = headerModelSel.value || 'auto';
        currentCloudModelMode = nextMode;
        if (qs('setCloudModelMode')) qs('setCloudModelMode').value = nextMode;
        applyState(_currentState, _currentMuted, currentOfflineMode, currentOfflineMode ? 'local' : 'cloud', _liveCallActive);
        persistAppearancePatch({ cloud_model_mode: nextMode });
        showToast('Routing: ' + nextMode);
      });
    }

    document.querySelectorAll('.starter-chip').forEach(function (btn) {
      btn.addEventListener('click', function () {
        useStarter((btn.textContent || '').trim());
      });
    });

    document.querySelectorAll('[data-jarvis-action]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        action(btn.dataset.jarvisAction);
      });
    });

    onClick(qs('newChatBtn'), startNewChat);
    var chatHistSearch = qs('chatHistorySearch');
    if (chatHistSearch) chatHistSearch.addEventListener('input', renderChatHistoryList);

    onClick(qs('sendBtn'), sendCmd);
    onClick(qs('stopBtn'), cancelInFlightRequest);

    // Memory & Sync
    onClick(qs('refreshMemoryBtn'), refreshMemoryWorkspace);
    onClick(qs('copyBridgeTokenBtn'), copyBridgeToken);
    onClick(qs('rotateBridgeTokenBtn'), rotateBridgeToken);
    onClick(qs('openExtensionFolderBtn'), openExtensionFolder);
    onClick(qs('importDropzone'), triggerImportPicker);

    var importInp = qs('importFileInput');
    if (importInp) {
      importInp.addEventListener('change', function () {
        handleImportFileInput(importInp);
      });
    }

    document.querySelectorAll('.filter-pill[data-provider]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        setMemoryProviderFilter(btn.dataset.provider || '');
      });
    });

    var memSearch = qs('memSearchInput');
    if (memSearch) memSearch.addEventListener('input', onMemorySearchInput);

    // Procedures
    var procSearch = qs('procSearch');
    if (procSearch) procSearch.addEventListener('input', renderProcedures);
    onClick(qs('refreshProceduresBtn'), loadProcedures);

    // Autonomous Tasks
    var taskForm = qs('taskLaunchForm');
    if (taskForm) taskForm.addEventListener('submit', startTaskFromForm);
    onClick(qs('refreshTasksBtn'), loadTasksList);
    onClick(qs('taskPauseBtn'), pauseSelectedTask);
    onClick(qs('taskResumeBtn'), function () { resumeTaskById(_selectedTaskId); });
    onClick(qs('taskCancelBtn'), cancelSelectedTask);
    onClick(qs('taskCopyResultBtn'), function () {
      if (_selectedTask && _selectedTask.final_output) {
        copyToClipboard(String(_selectedTask.final_output), qs('taskCopyResultBtn'));
      }
    });
    onClick(qs('chatTaskPauseBtn'), pauseSelectedTask);
    onClick(qs('chatTaskResumeBtn'), function () { resumeTaskById(_selectedTaskId); });
    onClick(qs('chatTaskCancelBtn'), cancelSelectedTask);
    onClick(qs('chatTaskOpenBtn'), function () { switchView('tasks'); });
    onClick(qs('taskApprovalApproveBtn'), function () { submitTaskApproval('approve', false); });
    onClick(qs('taskApprovalAllowSimilarBtn'), function () { submitTaskApproval('approve', true); });
    onClick(qs('taskApprovalDenyBtn'), function () { submitTaskApproval('deny', false); });
    var gAutoSel = qs('globalAutonomySelect');
    if (gAutoSel) {
      gAutoSel.addEventListener('change', function () {
        _taskModeManuallyPicked = false;
        updateAutonomySettings({ autonomy_mode: gAutoSel.value });
      });
    }
    var tAutoSel = qs('taskAutonomyMode');
    if (tAutoSel) {
      tAutoSel.addEventListener('change', function () {
        _taskModeManuallyPicked = true;
      });
    }
    var gNotifChk = qs('globalNotificationsToggle');
    if (gNotifChk) {
      gNotifChk.addEventListener('change', function () {
        updateAutonomySettings({ notifications_enabled: Boolean(gNotifChk.checked) });
      });
    }
    var hrCheck = qs('taskHighRiskConfirmCheck');
    if (hrCheck) {
      hrCheck.addEventListener('change', function () {
        var btn = qs('taskApprovalApproveBtn');
        var isHigh = Boolean(_pendingTaskApproval && String(_pendingTaskApproval.tier || '').toUpperCase() === 'HIGH_RISK');
        if (btn && isHigh) btn.disabled = !hrCheck.checked;
      });
    }

    // Settings
    document.querySelectorAll('.set-nav-btn[data-pane]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        switchSettingsPane(btn.dataset.pane);
      });
    });

    document.querySelectorAll('[data-theme-pick]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        applyTheme(btn.dataset.themePick, true);
      });
    });
    document.querySelectorAll('[data-accent-pick]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        applyAccent(btn.dataset.accentPick, true);
        showToast('Accent: ' + btn.dataset.accentPick.charAt(0).toUpperCase() + btn.dataset.accentPick.slice(1));
      });
    });
    document.querySelectorAll('[data-pill-pos-pick]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        applyPillPosition(btn.dataset.pillPosPick, true);
        showToast('Pill dock: ' + (btn.dataset.pillPosPick === 'bottom-center' ? 'Bottom Center' : 'Top Center'));
      });
    });

    onClick(qs('setModeCloud'), function () { setDefaultMode('cloud'); });
    onClick(qs('setModeLocal'), function () { setDefaultMode('local'); });

    var ollamaSel = qs('setOllamaSelect');
    if (ollamaSel) ollamaSel.addEventListener('change', syncCustomModelInput);

    document.querySelectorAll('[data-test-target]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        testConn(btn.dataset.testTarget, btn.dataset.testInput, btn.dataset.testMsg);
      });
    });

    document.querySelectorAll('[data-clear-key]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        clearKey(btn.dataset.clearKey, btn.dataset.clearMsg);
      });
    });

    document.querySelectorAll('.oauth-file-input').forEach(function (inp) {
      inp.addEventListener('change', function () {
        loadOAuthFile(inp, inp.dataset.oauthTarget, inp.dataset.oauthMsg);
      });
    });

    document.querySelectorAll('input[id^="plug_"]').forEach(function (chk) {
      chk.addEventListener('change', function () {
        if (chk.id === 'plug_cad_api' && qs('setEnableOnshape')) {
          qs('setEnableOnshape').checked = chk.checked;
          updateOnshapeVisibility();
        }
        if (chk.id === 'plug_gestures') {
          syncGesturesToggle(true);
        }
        markRestartNote();
      });
    });

    onClick(qs('refreshOllamaModelsBtn'), refreshOllamaModels);
    onClick(qs('copyPullCmdBtn'), function () {
      var cmd = qs('ollamaPullCmdText') ? qs('ollamaPullCmdText').textContent : 'ollama pull qwen3.5:4b';
      copyToClipboard(cmd, qs('copyPullCmdBtn'));
    });
    onClick(qs('refreshMicsBtn'), function () {
      var cur = qs('setMicSelect') ? qs('setMicSelect').value : undefined;
      refreshHardwareMicrophones(cur);
    });
    onClick(qs('refreshCamerasBtn'), function () {
      var cur = qs('setGestureCamSelect') ? qs('setGestureCamSelect').value : undefined;
      refreshHardwareCameras(cur, true);
    });
    onClick(qs('addDocFolderBtn'), addDocFolder);
    var dfInp = qs('docFolderInput');
    if (dfInp) {
      dfInp.addEventListener('keydown', function (ev) {
        if (ev.key === 'Enter') {
          ev.preventDefault();
          addDocFolder();
        }
      });
    }
    var onshapeCb = qs('setEnableOnshape');
    if (onshapeCb) onshapeCb.addEventListener('change', updateOnshapeVisibility);
    var gesturesCb = qs('setGesturesEnabled');
    if (gesturesCb) {
      gesturesCb.addEventListener('change', function () {
        syncGesturesToggle(false);
      });
    }

    onClick(qs('factoryResetBtn'), triggerFactoryReset);
    onClick(qs('saveSettingsBtn'), saveSettingsForm);
    var apiTierSel = qs('setApiTier');
    if (apiTierSel) {
      apiTierSel.addEventListener('change', function () {
        apiFetch('/api/settings/api-tier', {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ api_tier: apiTierSel.value })
        })
          .then(function (r) { return r.json(); })
          .then(function (res) {
            if (!res || !res.ok) {
              showToast(formatApiError(res, null, 'Failed updating API tier'));
              return;
            }
            var envBadge = qs('apiTierEnvBadge');
            if (envBadge) envBadge.classList.toggle('hidden', !res.env_override);
            showToast('API Tier: ' + String(res.api_tier || apiTierSel.value));
          })
          .catch(function () { showToast('Failed updating API tier'); });
      });
    }
    var bpSel = qs('setBrowserProfileMode');
    if (bpSel) {
      bpSel.addEventListener('change', function () {
        apiFetch('/api/settings/browser-profile', {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ browser_profile_mode: bpSel.value })
        })
          .then(function (r) { return r.json(); })
          .then(function (res) {
            if (!res || !res.ok) {
              setInlineMsg('browserProfileStatusMsg', formatApiError(res, null, 'Failed updating browser profile'), 'err');
              return;
            }
            setInlineMsg('browserProfileStatusMsg', 'Browser profile: ' + res.browser_profile_mode, 'ok');
          })
          .catch(function () {
            setInlineMsg('browserProfileStatusMsg', 'Failed updating browser profile', 'err');
          });
      });
    }
    onClick(qs('openJarvisBrowserBtn'), function () {
      setInlineMsg('browserProfileStatusMsg', 'Launching Jarvis browser for sign-in...', '');
      apiFetch('/api/browser/open-signin', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({})
      })
        .then(function (r) { return r.json(); })
        .then(function (res) {
          if (!res || !res.ok) {
            setInlineMsg('browserProfileStatusMsg', formatApiError(res, null, 'Failed launching browser'), 'err');
            return;
          }
          setInlineMsg('browserProfileStatusMsg', 'Opened ' + (res.exe || 'browser') + ' on persistent profile. Sign in, then close it before running tasks.', 'ok');
        })
        .catch(function () {
          setInlineMsg('browserProfileStatusMsg', 'Failed launching browser', 'err');
        });
    });
    onClick(qs('wizModeCloud'), function () { setWizMode('cloud'); });
    onClick(qs('wizModeLocal'), function () { setWizMode('local'); });
    onClick(qs('finishSetupBtn'), finishSetup);
    onClick(qs('mGestureModePill'), toggleGestureMode);
    onClick(qs('modulesToggleRow'), toggleModules);
    onClick(qs('debugStreamToggleRow'), toggleDebugStream);
    onClick(qs('approvalApproveBtn'), function () { submitApprovalDecision(true); });
    onClick(qs('approvalDenyBtn'), function () { submitApprovalDecision(false); });

    wireResizeGrip();
  }

  bindUiEvents();
  applyTheme('auto', false);
  applyAccent('mono', false);
  applyPillPosition('top-center', false);
  updateShellChrome();
  renderVisualizers();

  var _bootStarted = false;
  function bootHud() {
    if (_bootStarted) return;
    _bootStarted = true;
    resolveSessionToken().then(function () {
      refreshRegistrySystemTheme();
      connect();
      loadSettingsState();
      loadChatSessions({ autoSelectLatest: false });
      loadTasksList();
    });
  }

  resolveSessionToken().then(bootHud);
})();
