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

  function formatBytes(bytes) {
    var b = Number(bytes || 0);
    if (!b) return '0 B';
    if (b < 1024) return b + ' B';
    if (b < 1024 * 1024) return (b / 1024).toFixed(1) + ' KB';
    return (b / (1024 * 1024)).toFixed(2) + ' MB';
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
      if (!btn) return;
      var orig = btn.textContent;
      btn.textContent = 'Copied';
      setTimeout(function () { btn.textContent = orig; }, 1200);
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

  // ── Layout / Navigation / Window Shell ───────────────────────
  var VIEW_TITLES = {
    chat: 'Chat',
    memory: 'Memory & Sync',
    procedures: 'Procedures',
    settings: 'Settings'
  };
  var currentView = 'chat';
  var sidebarCollapsed = false;
  var inspectorOpen = false;
  var compactMode = false;

  function updateShellChrome() {
    var shell = qs('appShell');
    var narrow = window.innerWidth <= 720 || compactMode;
    shell.classList.toggle('sidebar-collapsed', sidebarCollapsed);
    shell.classList.toggle('compact-mode', compactMode);

    qs('expandSidebarBtn').classList.toggle('hidden', !(sidebarCollapsed && !narrow));
    qs('compactNav').classList.toggle('hidden', !narrow);
    qs('viewTitle').classList.toggle('hidden', narrow);
    qs('headerCompactBtn').classList.toggle('hidden', !compactMode);
    qs('sidebarInspectorBtn').classList.toggle('active', inspectorOpen);
    qs('headerInspectorBtn').classList.toggle('active', inspectorOpen);
    qs('sidebarCompactBtn').classList.toggle('active', compactMode);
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
    document.querySelectorAll('.compact-tab').forEach(function (el) {
      el.classList.toggle('active', el.dataset.view === view);
    });

    qs('viewTitle').textContent = VIEW_TITLES[view];

    if (view === 'procedures') loadProcedures();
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
    if (view === 'chat') {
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
    qs('inspector').classList.toggle('hidden', !inspectorOpen);
    updateShellChrome();
  }

  function toggleCompactMode() {
    if (window.pywebview && window.pywebview.api && window.pywebview.api.toggle_compact_mode) {
      window.pywebview.api.toggle_compact_mode().then(function (res) {
        compactMode = Boolean(res && res.compact);
        if (compactMode && inspectorOpen) toggleInspector(false);
        updateShellChrome();
      }).catch(function () {});
    } else {
      compactMode = !compactMode;
      updateShellChrome();
    }
  }

  function toggleFullscreen() {
    if (window.pywebview && window.pywebview.api && window.pywebview.api.toggle_fullscreen) {
      window.pywebview.api.toggle_fullscreen().catch(function () {});
    }
  }

  window.addEventListener('resize', updateShellChrome);
  updateShellChrome();

  // ── Chat State & Rendering ───────────────────────────────────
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
    if (!tsStr) return formatTime();
    var raw = String(tsStr).trim();
    if (raw.length >= 19 && raw.charAt(10) === ' ') {
      return raw.slice(11, 19);
    }
    return raw.slice(0, 16);
  }

  function scrollChatToBottom() {
    chatScroll.scrollTop = chatScroll.scrollHeight;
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

  function appendUserMessage(text) {
    hideEmptyState();
    activeTurn = null;
    var wrap = document.createElement('div');
    wrap.className = 'msg-user-wrap';
    var bubble = document.createElement('div');
    bubble.className = 'msg-user';
    bubble.textContent = text;
    wrap.appendChild(bubble);
    chatThread.appendChild(wrap);
    trimChatNodes();
    scrollChatToBottom();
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

    var root = document.createElement('div');
    root.className = 'msg-assistant';

    var meta = document.createElement('div');
    meta.className = 'msg-meta';
    var authorEl = document.createElement('span');
    authorEl.className = 'msg-author';
    authorEl.textContent = authorLabel || 'Jarvis';
    var modelBadgeEl = document.createElement('span');
    modelBadgeEl.className = 'msg-model-badge' + (badgeTxt ? '' : ' hidden');
    modelBadgeEl.textContent = badgeTxt;
    var timeEl = document.createElement('span');
    timeEl.textContent = formatMsgTime(tsLabel);
    meta.appendChild(authorEl);
    meta.appendChild(modelBadgeEl);
    meta.appendChild(timeEl);

    var toolList = document.createElement('div');
    toolList.className = 'tool-list hidden';

    var thinkingEl = document.createElement('div');
    thinkingEl.className = 'msg-thinking hidden';

    var proseEl = document.createElement('div');
    proseEl.className = 'msg-prose hidden';

    root.appendChild(meta);
    root.appendChild(toolList);
    root.appendChild(thinkingEl);
    root.appendChild(proseEl);
    chatThread.appendChild(root);
    trimChatNodes();
    scrollChatToBottom();

    activeTurn = {
      root: root,
      authorEl: authorEl,
      modelBadgeEl: modelBadgeEl,
      toolList: toolList,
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
    turn.toolList.classList.remove('hidden');

    var row = turn.toolRows[toolName];
    if (!row || (status === 'running' && row.dataset.done === '1')) {
      row = document.createElement('div');
      row.className = 'tool-row';
      row.innerHTML =
        '<button class="tool-summary" type="button">' +
          '<span class="tool-summary-left">' +
            '<span class="tool-dot"></span>' +
            '<span class="tool-name"></span>' +
          '</span>' +
          '<span class="tool-timing"></span>' +
        '</button>' +
        '<div class="tool-detail"></div>';
      row.querySelector('.tool-summary').addEventListener('click', function () {
        row.classList.toggle('open');
      });
      turn.toolList.appendChild(row);
      turn.toolRows[toolName] = row;
    }

    var dot = row.querySelector('.tool-dot');
    var nameEl = row.querySelector('.tool-name');
    var timingEl = row.querySelector('.tool-timing');
    var detailEl = row.querySelector('.tool-detail');

    nameEl.textContent = toolName;
    dot.className = 'tool-dot ' + (status === 'running' ? 'running' : ((status === 'error' || status === 'denied') ? 'error' : 'ok'));

    if (status === 'running') {
      row.dataset.done = '0';
      timingEl.textContent = 'running';
      detailEl.textContent = 'Executing ' + toolName + '...';
    } else {
      row.dataset.done = '1';
      var msTxt = durationMs != null ? durationMs + 'ms' : 'done';
      timingEl.textContent = status === 'denied' ? 'denied' : msTxt;
      var statusText = status === 'denied' ? 'Denied by user policy' : (status === 'error' ? 'Failed' : 'Completed');
      detailEl.textContent = statusText + ' (' + msTxt + ')';
    }
    scrollChatToBottom();
  }

  function finalizeAssistantTurn(authorLabel, text, isError, tsLabel, modelBadge) {
    var turn = ensureAssistantTurn(authorLabel, tsLabel, modelBadge);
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
    turn.finalized = true;
    activeTurn = null;
    scrollChatToBottom();
  }

  function clearChatView() {
    while (chatThread.firstChild) {
      chatThread.removeChild(chatThread.firstChild);
    }
    chatThread.appendChild(chatEmpty);
    chatEmpty.classList.remove('hidden');
    activeTurn = null;
    pendingEchoQueue = [];
  }

  // ── Persistent Chat History Sidebar ──────────────────────────
  function renderChatHistoryList() {
    var listEl = qs('chatHistoryList');
    if (!listEl) return;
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
      var svgNs = 'http://www.w3.org/2000/svg';
      var svg = document.createElementNS(svgNs, 'svg');
      svg.setAttribute('width', '13');
      svg.setAttribute('height', '13');
      svg.setAttribute('viewBox', '0 0 24 24');
      svg.setAttribute('fill', 'none');
      svg.setAttribute('stroke', 'currentColor');
      svg.setAttribute('stroke-width', '1.9');
      svg.setAttribute('stroke-linecap', 'round');
      svg.setAttribute('stroke-linejoin', 'round');
      ['M3 6h18', 'M19 6l-1 14H6L5 6', 'M10 11v6', 'M14 11v6', 'M9 6V4h6v2'].forEach(function (d) {
        var pathEl = document.createElementNS(svgNs, 'path');
        pathEl.setAttribute('d', d);
        svg.appendChild(pathEl);
      });
      delBtn.appendChild(svg);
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
    activeChatSessionId = null;
    clearChatView();
    renderChatHistoryList();
    switchView('chat');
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
        clearChatView();
        var msgs = Array.isArray(data.messages) ? data.messages : [];
        var author = String(data.mode || '').toLowerCase() === 'local' ? 'Local · Qwen' : 'Jarvis';
        msgs.forEach(function (m) {
          if (m.role === 'user') {
            appendUserMessage(String(m.content || ''));
          } else {
            finalizeAssistantTurn(author, String(m.content || ''), false, m.timestamp || '');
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

  // ── Inspector Debug Stream ───────────────────────────────────
  var streamEl = qs('stream');
  var STREAM_MAX = 150;

  function addLogLine(src, text, ms) {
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
  var STATE_DOT = {
    SETUP_REQUIRED: '#F59E0B',
    ASLEEP: '#5A616E',
    LISTENING: '#34D399',
    CONNECTING: '#F59E0B',
    THINKING: '#F59E0B',
    EXECUTING: '#5E6AD2',
    SPEAKING: '#A78BFA',
    MUTED: '#F87171'
  };

  var STATE_LABEL = {
    SETUP_REQUIRED: 'Setup required',
    ASLEEP: 'Standby',
    LISTENING: 'Listening',
    CONNECTING: 'Connecting',
    THINKING: 'Thinking',
    EXECUTING: 'Executing',
    SPEAKING: 'Speaking',
    MUTED: 'Muted'
  };

  var currentOfflineMode = false;

  function applyState(state, muted, offlineMode, activeBrain) {
    var s = (state || 'ASLEEP').toUpperCase();
    var effective = muted ? 'MUTED' : s;

    qs('statusDot').style.background = STATE_DOT[effective] || STATE_DOT.ASLEEP;
    qs('stateLabel').textContent = STATE_LABEL[effective] || effective;

    var isLocal = Boolean(offlineMode) || activeBrain === 'local' || activeBrain === 'Local Ollama';
    currentOfflineMode = isLocal;
    qs('brainCloudBtn').classList.toggle('active', !isLocal);
    qs('brainLocalBtn').classList.toggle('active', isLocal);

    var wakeBtn = qs('dockSleep');
    wakeBtn.classList.toggle('active-sleep', s === 'LISTENING' || s === 'CONNECTING');
    qs('wakeBtnLabel').textContent = s === 'LISTENING' ? 'Listening' : 'Listen';

    var stopBtn = qs('dockStopSpeak');
    var isSpeaking = s === 'SPEAKING';
    stopBtn.classList.toggle('hidden', !isSpeaking);
    stopBtn.classList.toggle('active-speak', isSpeaking);

    var muteBtn = qs('dockMute');
    muteBtn.classList.toggle('active-mute', Boolean(muted));
    qs('muteBtnLabel').textContent = muted ? 'Muted' : 'Mute';
  }

  function applyTelemetry(d) {
    if (!d) return;
    var hw = d.hardware || {};
    var j = d.jarvis || {};

    var cpu = Number(hw.cpu_pct || 0);
    qs('cpuVal').textContent = cpu.toFixed(0) + '%';
    var cpuBar = qs('cpuBar');
    cpuBar.style.width = clamp(cpu, 0, 100) + '%';
    cpuBar.style.background = cpu > 80 ? '#F87171' : cpu > 60 ? '#F59E0B' : '#8B929E';

    var ramUsed = Number(hw.ram_used_gb || 0);
    var ramTot = Number(hw.ram_total_gb || 0);
    var ramPct = Number(hw.ram_pct || 0);
    qs('ramVal').textContent = ramUsed.toFixed(1) + ' GB';
    qs('ramSub').textContent = ramUsed.toFixed(1) + ' / ' + ramTot.toFixed(1) + ' GB';
    var ramBar = qs('ramBar');
    ramBar.style.width = clamp(ramPct, 0, 100) + '%';
    ramBar.style.background = ramPct > 85 ? '#F87171' : ramPct > 70 ? '#F59E0B' : '#8B929E';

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
      gpuBar.style.background = gpuUtil > 80 ? '#F87171' : gpuUtil > 60 ? '#F59E0B' : '#8B929E';

      qs('vramVal').textContent = vUsed.toFixed(2) + ' GB';
      qs('vramSub').textContent = vUsed.toFixed(2) + ' / ' + vTot.toFixed(1) + ' GB';
      var vBar = qs('vramBar');
      vBar.style.width = clamp(vPct, 0, 100) + '%';
      vBar.style.background = vPct > 85 ? '#F87171' : vPct > 70 ? '#F59E0B' : '#8B929E';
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
      bBar.style.background = bp < 20 && !hw.battery.plugged ? '#F87171' : '#8B929E';
    } else {
      qs('battVal').textContent = 'AC';
      qs('battSub').textContent = 'Plugged in';
      qs('battBar').style.width = '100%';
    }

    var active = 0;
    function modSet(id, on, label) {
      var el = qs(id);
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
    var gestTxt = gActive ? ('Active · ' + gmLbl) : 'Off';
    qs('mGestures').textContent = gestTxt;
    qs('mGestures').className = 'mod-val ' + (gActive ? 'on' : 'off');
    var mPill = qs('mGestureModePill');
    if (mPill) {
      mPill.classList.toggle('hidden', !gActive);
      mPill.dataset.currentMode = gmRaw;
      mPill.textContent = gmRaw === 'media' ? 'Switch Desktop' : 'Switch Media';
    }
    if (gActive) active++;

    qs('modCount').textContent = String(active);

    applyState(j.state, j.muted, j.offline_mode, j.active_brain);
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

  // ── Actions & Command Sending ────────────────────────────────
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

  var cmdInput = qs('cmdInput');

  function autoResizeComposer() {
    cmdInput.style.height = 'auto';
    cmdInput.style.height = Math.min(cmdInput.scrollHeight, 180) + 'px';
  }

  cmdInput.addEventListener('input', autoResizeComposer);
  cmdInput.addEventListener('keydown', function (ev) {
    if (ev.key === 'Enter' && !ev.shiftKey) {
      ev.preventDefault();
      sendCmd();
    }
  });

  function sendCmd() {
    var txt = (cmdInput.value || '').trim();
    if (!txt) return;
    cmdInput.value = '';
    autoResizeComposer();
    pendingEchoQueue.push(txt);
    appendUserMessage(txt);
    if (currentOfflineMode) {
      setTurnThinking('Thinking locally...');
    }

    apiFetch('/api/hud/command', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text: txt, session_id: activeChatSessionId || null })
    })
      .then(function (r) {
        return r.text().then(function (rawText) {
          return { ok: r.ok, status: r.status, statusText: r.statusText, data: parseJsonSafe(rawText), rawText: rawText };
        });
      })
      .then(function (resp) {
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
        // Fallback render if WebSocket was disconnected
        if (res.reply && (!ws || ws.readyState !== 1) && activeTurn && !activeTurn.finalized) {
          var label = res.source === 'procedure_cache' ? 'Procedure Cache' : (modelBadge ? 'Jarvis' : 'Local · Qwen');
          finalizeAssistantTurn(label, res.reply, false, '', modelBadge);
        }
      })
      .catch(function () {
        finalizeAssistantTurn('System', 'Failed to reach local backend.', true);
      });
  }

  function useStarter(text) {
    switchView('chat');
    cmdInput.value = text;
    autoResizeComposer();
    sendCmd();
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
        if (res && res.ok) {
          refreshMemoryWorkspace();
        }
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
        if (!res || !res.ok) {
          if (res && (res.error || res.detail)) {
            addLogLine('Hardware', 'Microphones: ' + (res.error || res.detail));
          }
          return;
        }
        detectedMicrophones = Array.isArray(res.microphones) ? res.microphones.slice() : [];
        var sel = overrideSelected !== undefined ? overrideSelected : (res.selected || '');
        populateMicSelect(detectedMicrophones, sel);
      })
      .catch(function (err) {
        addLogLine('Hardware', 'Microphones request failed: ' + (err && err.message ? err.message : 'network error'));
      });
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
        if (!res || !res.ok) {
          if (res && (res.error || res.detail)) {
            addLogLine('Hardware', 'Cameras: ' + (res.error || res.detail));
          }
          return;
        }
        var selObj = res.selected || {};
        var wantName = overrideSelected !== undefined ? overrideSelected : (selObj.name || '');
        populateCameraSelect(res.cameras || [], wantName);
      })
      .catch(function (err) {
        addLogLine('Hardware', 'Cameras request failed: ' + (err && err.message ? err.message : 'network error'));
      });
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
    qs('setUserName').value = s.user_name || '';
    qs('setUserContext').value = s.user_context || '';
    setDefaultMode(s.default_mode || 'cloud');
    if (qs('setCloudModelMode')) {
      var cmm = String(s.cloud_model_mode || 'auto').toLowerCase();
      qs('setCloudModelMode').value = ['auto', 'fast', 'balanced', 'deep'].indexOf(cmm) !== -1 ? cmm : 'auto';
    }
    if (qs('setResponseStyle')) qs('setResponseStyle').value = s.response_style === 'concise' ? 'concise' : 'detailed';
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

  function triggerFactoryReset() {
    if (!resetArmed) {
      resetArmed = true;
      qs('factoryResetBtn').textContent = 'Confirm Wipe?';
      setInlineMsg('saveMsg', 'Click "Confirm Wipe?" again to wipe vault and reset.', 'warn');
      return;
    }
    resetArmed = false;
    setInlineMsg('saveMsg', 'Wiping vault and resetting...', '');
    apiFetch('/api/settings/factory_reset', { method: 'POST' })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (res.ok) {
          applySettingsResponse(res);
          qs('onboardingView').classList.remove('hidden');
          switchView('chat');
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
      response_style: qs('setResponseStyle') ? (qs('setResponseStyle').value || 'detailed') : 'detailed',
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

  // ── Command Palette (Ctrl+K) & Keyboard Shortcuts ────────────
  var COMMANDS = [
    { label: 'New Chat', hint: 'Chat', run: function () { startNewChat(); } },
    { label: 'Go to Chat', hint: 'View', run: function () { switchView('chat'); } },
    { label: 'Go to Memory & Sync', hint: 'View', run: function () { switchView('memory'); } },
    { label: 'Go to Procedures', hint: 'View', run: function () { switchView('procedures'); } },
    { label: 'Open Settings', hint: 'Ctrl+,', run: function () { switchView('settings'); } },
    { label: 'Toggle Cloud / Local Brain', hint: 'Mode', run: function () { action('toggle_offline_mode'); } },
    { label: 'Toggle Sidebar', hint: 'Ctrl+B', run: function () { toggleSidebar(); } },
    { label: 'Toggle Inspector', hint: 'Ctrl+I', run: function () { toggleInspector(); } },
    { label: 'Toggle Compact Mode', hint: 'Window', run: function () { toggleCompactMode(); } },
    { label: 'Toggle Fullscreen', hint: 'F11', run: function () { toggleFullscreen(); } },
    { label: 'Toggle Hand Gestures', hint: 'Input', run: function () { action('toggle_gestures'); } },
    { label: 'Toggle Mic Mute', hint: 'Audio', run: function () { action('toggle_mute'); } },
    { label: 'Stop Speaking', hint: 'Audio', run: function () { action('stop_speaking'); } },
    { label: 'Clear Chat View', hint: 'Chat', run: function () { clearChatView(); } }
  ];
  var paletteOpen = false;
  var paletteFiltered = [];
  var paletteIndex = 0;

  function renderPalette() {
    var q = (qs('paletteInput').value || '').trim().toLowerCase();
    paletteFiltered = COMMANDS.filter(function (c) {
      return !q || c.label.toLowerCase().indexOf(q) !== -1 || c.hint.toLowerCase().indexOf(q) !== -1;
    });
    if (paletteIndex >= paletteFiltered.length) paletteIndex = 0;
    var list = qs('paletteList');
    list.replaceChildren();
    paletteFiltered.forEach(function (cmd, idx) {
      var btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'palette-item' + (idx === paletteIndex ? ' selected' : '');
      var lblSpan = document.createElement('span');
      lblSpan.textContent = String(cmd.label || '');
      var kbdEl = document.createElement('kbd');
      kbdEl.textContent = String(cmd.hint || '');
      btn.appendChild(lblSpan);
      btn.appendChild(kbdEl);
      btn.addEventListener('click', function () {
        closeCommandPalette();
        cmd.run();
      });
      list.appendChild(btn);
    });
  }

  function openCommandPalette() {
    paletteOpen = true;
    paletteIndex = 0;
    qs('paletteBackdrop').classList.remove('hidden');
    var inp = qs('paletteInput');
    inp.value = '';
    renderPalette();
    inp.focus();
  }

  function closeCommandPalette() {
    paletteOpen = false;
    qs('paletteBackdrop').classList.add('hidden');
  }

  qs('paletteInput').addEventListener('input', function () {
    paletteIndex = 0;
    renderPalette();
  });

  qs('paletteInput').addEventListener('keydown', function (ev) {
    if (ev.key === 'ArrowDown') {
      ev.preventDefault();
      if (paletteFiltered.length) {
        paletteIndex = (paletteIndex + 1) % paletteFiltered.length;
        renderPalette();
      }
    } else if (ev.key === 'ArrowUp') {
      ev.preventDefault();
      if (paletteFiltered.length) {
        paletteIndex = (paletteIndex - 1 + paletteFiltered.length) % paletteFiltered.length;
        renderPalette();
      }
    } else if (ev.key === 'Enter') {
      ev.preventDefault();
      var chosen = paletteFiltered[paletteIndex];
      if (chosen) {
        closeCommandPalette();
        chosen.run();
      }
    }
  });

  document.addEventListener('keydown', function (ev) {
    var ctrl = ev.ctrlKey || ev.metaKey;
    if (ctrl && ev.key.toLowerCase() === 'k') {
      ev.preventDefault();
      if (paletteOpen) closeCommandPalette();
      else openCommandPalette();
      return;
    }
    if (ctrl && ev.key.toLowerCase() === 'b') {
      ev.preventDefault();
      toggleSidebar();
      return;
    }
    if (ctrl && ev.key.toLowerCase() === 'i') {
      ev.preventDefault();
      toggleInspector();
      return;
    }
    if (ctrl && ev.key === ',') {
      ev.preventDefault();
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
      } else if (paletteOpen) {
        closeCommandPalette();
      } else if (inspectorOpen) {
        toggleInspector(false);
      }
    }
  });

  // ── Permission Broker Approval Queue UI ─────────────────────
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
      return;
    }

    var req = _approvalQueue.shift();
    _activeApproval = req;
    _updateQueueBadge();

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
      if (remMs <= 0) {
        submitApprovalDecision(false, 'client_timeout');
      }
    }

    tickCountdown();
    _approvalCountdownTimer = setInterval(tickCountdown, 100);

    if (backdrop) backdrop.classList.remove('hidden');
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
          // Only clear reconnect backoff/banner once an authenticated frame arrives
          if (!wsAuthed) {
            wsAuthed = true;
            _hasConnectedOnce = true;
            backoff = 500;
            banner.classList.remove('visible');
          }
          if (msg.type === 'pong') {
            return;
          } else if (msg.type === 'telemetry') {
            applyTelemetry(msg.data);
          } else if (msg.type === 'state') {
            applyState(msg.state, msg.muted, currentOfflineMode);
          } else if (msg.type === 'logs_init' && Array.isArray(msg.logs)) {
            streamEl.innerHTML = '';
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
            addLogLine('Jarvis', (badgeLbl ? '[' + badgeLbl + '] ' : '') + msg.text);
            finalizeAssistantTurn('Jarvis', msg.text, false, '', badgeLbl);
          } else if (msg.type === 'local_reply' && msg.text) {
            finalizeAssistantTurn('Local · Qwen', msg.text, false);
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
          banner.classList.remove('visible');
        } else {
          addLogLine('WebSocket', 'Disconnected (code=' + code + reason + ') — retry in ' + waitSec + 's');
          banner.classList.add('visible');
          bannerText.textContent = 'Backend offline (WS ' + code + ') — reconnecting in ' + waitSec + 's...';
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

  // ── CSP-Safe DOM Event Bindings ──────────────────────────────
  function onClick(el, fn) {
    if (el) el.addEventListener('click', fn);
  }

  function bindUiEvents() {
    onClick(qs('collapseSidebarBtn'), toggleSidebar);
    onClick(qs('expandSidebarBtn'), toggleSidebar);
    onClick(qs('sidebarInspectorBtn'), function () { toggleInspector(); });
    onClick(qs('headerInspectorBtn'), function () { toggleInspector(); });
    onClick(qs('closeInspectorBtn'), function () { toggleInspector(false); });
    onClick(qs('sidebarCompactBtn'), toggleCompactMode);
    onClick(qs('headerCompactBtn'), toggleCompactMode);
    onClick(qs('cmdPaletteBtn'), openCommandPalette);

    var backdrop = qs('paletteBackdrop');
    onClick(backdrop, function (ev) {
      if (ev.target === backdrop) closeCommandPalette();
    });

    document.querySelectorAll('.nav-item[data-view], .compact-tab[data-view]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        switchView(btn.dataset.view);
      });
    });

    onClick(qs('brainCloudBtn'), function () { setBrainMode('cloud'); });
    onClick(qs('brainLocalBtn'), function () { setBrainMode('local'); });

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

    var procSearch = qs('procSearch');
    if (procSearch) procSearch.addEventListener('input', renderProcedures);
    onClick(qs('refreshProceduresBtn'), loadProcedures);

    document.querySelectorAll('.set-nav-btn[data-pane]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        switchSettingsPane(btn.dataset.pane);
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
    onClick(qs('wizModeCloud'), function () { setWizMode('cloud'); });
    onClick(qs('wizModeLocal'), function () { setWizMode('local'); });
    onClick(qs('finishSetupBtn'), finishSetup);
    onClick(qs('mGestureModePill'), toggleGestureMode);
    onClick(qs('modulesToggleRow'), toggleModules);
    onClick(qs('debugStreamToggleRow'), toggleDebugStream);
    onClick(qs('approvalApproveBtn'), function () { submitApprovalDecision(true); });
    onClick(qs('approvalDenyBtn'), function () { submitApprovalDecision(false); });
  }

  bindUiEvents();

  var _bootStarted = false;
  function bootHud() {
    if (_bootStarted) return;
    _bootStarted = true;
    resolveSessionToken().then(function () {
      connect();
      loadSettingsState();
      loadChatSessions({ autoSelectLatest: true });
    });
  }

  resolveSessionToken().then(bootHud);
})();
