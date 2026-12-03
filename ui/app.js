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

  // ── Safe Markdown Renderer ───────────────────────────────────
  var _codeStore = [];

  function renderInlineMd(raw) {
    var s = escapeHtml(raw);
    var codes = [];
    s = s.replace(/`([^`]+)`/g, function (_, code) {
      codes.push('<code>' + code + '</code>');
      return '\u0000ICODE' + (codes.length - 1) + '\u0000';
    });
    s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, function (_, label, url) {
      return '<a href="' + url + '" target="_blank" rel="noopener noreferrer">' + label + '</a>';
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
  var MAX_CHAT_NODES = 160;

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

  function ensureAssistantTurn(authorLabel) {
    hideEmptyState();
    if (activeTurn && !activeTurn.finalized) {
      if (authorLabel && activeTurn.authorEl) {
        activeTurn.authorEl.textContent = authorLabel;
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
    var timeEl = document.createElement('span');
    timeEl.textContent = formatTime();
    meta.appendChild(authorEl);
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
      toolList: toolList,
      thinkingEl: thinkingEl,
      proseEl: proseEl,
      toolRows: {},
      finalized: false
    };
    return activeTurn;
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
    dot.className = 'tool-dot ' + (status === 'running' ? 'running' : (status === 'error' ? 'error' : 'ok'));

    if (status === 'running') {
      row.dataset.done = '0';
      timingEl.textContent = 'running';
      detailEl.textContent = 'Executing ' + toolName + '...';
    } else {
      row.dataset.done = '1';
      var msTxt = durationMs != null ? durationMs + 'ms' : 'done';
      timingEl.textContent = msTxt;
      detailEl.textContent = (status === 'error' ? 'Failed' : 'Completed') + ' (' + msTxt + ')';
    }
    scrollChatToBottom();
  }

  function finalizeAssistantTurn(authorLabel, text, isError) {
    var turn = ensureAssistantTurn(authorLabel);
    turn.thinkingEl.classList.add('hidden');
    turn.proseEl.classList.remove('hidden');
    if (isError) {
      turn.proseEl.innerHTML = '<div class="msg-error">' + escapeHtml(text) + '</div>';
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

    var gestTxt = j.gestures_active ? (j.gesture_mode || 'Active') : 'Off';
    qs('mGestures').textContent = gestTxt;
    qs('mGestures').className = 'mod-val ' + (j.gestures_active ? 'on' : 'off');
    if (j.gestures_active) active++;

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
    return fetch('/api/hud/action', {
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

    fetch('/api/hud/command', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text: txt })
    })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (!res || !res.ok) {
          finalizeAssistantTurn('Jarvis', (res && res.error) || 'Command failed.', true);
          return;
        }
        // Fallback render if WebSocket was disconnected
        if (res.reply && (!ws || ws.readyState !== 1) && activeTurn && !activeTurn.finalized) {
          var label = res.source === 'procedure_cache' ? 'Procedure Cache' : 'Local · Qwen';
          finalizeAssistantTurn(label, res.reply, false);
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

  function loadProcedures() {
    var tbody = qs('procTableBody');
    fetch('/api/procedures')
      .then(function (r) { return r.json(); })
      .then(function (res) {
        cachedProcedures = (res && Array.isArray(res.procedures)) ? res.procedures : [];
        renderProcedures();
      })
      .catch(function () {
        if (tbody) tbody.innerHTML = '<tr><td colspan="6" class="empty-cell">Could not load procedures.</td></tr>';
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
      tbody.innerHTML = '<tr><td colspan="6" class="empty-cell">No matching procedures found.</td></tr>';
      return;
    }

    tbody.innerHTML = '';
    rows.forEach(function (p) {
      var tr = document.createElement('tr');
      var toolsHtml = (Array.isArray(p.tools) ? p.tools : []).map(function (t) {
        return '<span class="mono-pill">' + escapeHtml(t) + '</span>';
      }).join('') || '<span class="mono-pill">—</span>';

      var statusCls = p.status === 'stale' ? 'proc-status stale' : 'proc-status';
      var lastUsed = p.last_used ? escapeHtml(String(p.last_used).replace('T', ' ')) : '—';

      tr.innerHTML =
        '<td>' + escapeHtml(p.intent_template || '') + '</td>' +
        '<td>' + toolsHtml + '</td>' +
        '<td><span class="' + statusCls + '">' + escapeHtml(p.status || 'active') + '</span></td>' +
        '<td>' + Number(p.success_count || 0) + ' / ' + Number(p.fail_count || 0) + '</td>' +
        '<td>' + lastUsed + '</td>' +
        '<td style="text-align:right"><button class="btn-ghost-danger" type="button">Delete</button></td>';

      tr.querySelector('.btn-ghost-danger').addEventListener('click', function () {
        deleteProcedure(p.id);
      });
      tbody.appendChild(tr);
    });
  }

  function deleteProcedure(id) {
    fetch('/api/procedures/' + encodeURIComponent(id), { method: 'DELETE' })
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
    fetch('/api/memory/stats')
      .then(function (r) { return r.json(); })
      .then(function (s) {
        if (!s) return;
        qs('localMemSummary').textContent =
          'Local DB: ' + Number(s.turns || 0) + ' turns · ' + Number(s.facts || 0) + ' facts · ' + formatBytes(s.db_size_bytes);
      })
      .catch(function () {});

    fetch('/api/memory/bridge-status')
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
    fetch('/api/memory/bridge-token', {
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
    fetch('/api/memory/bridge-token', {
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
    fetch('/api/memory/open-extension-folder', { method: 'POST' })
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
    fetch('/api/memory/import', { method: 'POST', body: fd })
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

  function loadMemoryArchive() {
    var listEl = qs('memThreadList');
    if (!listEl) return;
    var q = (qs('memSearchInput').value || '').trim();
    if (q) {
      var sUrl = '/api/memory/search?q=' + encodeURIComponent(q) + '&provider=' + encodeURIComponent(memProviderFilter) + '&limit=25';
      fetch(sUrl)
        .then(function (r) { return r.json(); })
        .then(function (res) {
          var results = (res && Array.isArray(res.results)) ? res.results : [];
          renderArchiveItems(results, true);
        })
        .catch(function () {
          listEl.innerHTML = '<div class="archive-empty">Search failed.</div>';
        });
      return;
    }

    var tUrl = '/api/memory/threads?provider=' + encodeURIComponent(memProviderFilter) + '&limit=30';
    fetch(tUrl)
      .then(function (r) { return r.json(); })
      .then(function (res) {
        var threads = (res && Array.isArray(res.threads)) ? res.threads : [];
        renderArchiveItems(threads, false);
      })
      .catch(function () {
        listEl.innerHTML = '<div class="archive-empty">Could not load threads.</div>';
      });
  }

  function renderArchiveItems(items, isSearchMode) {
    var listEl = qs('memThreadList');
    if (!items.length) {
      listEl.innerHTML = '<div class="archive-empty">' + (isSearchMode ? 'No matching conversations found.' : 'No synced external conversations yet.') + '</div>';
      return;
    }

    listEl.innerHTML = '';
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

      var previewHtml = '';
      if (isSearchMode) {
        previewHtml = '<div class="preview-turn"><span class="preview-role">match</span>' + escapeHtml(item.snippet || '') + '</div>';
      } else {
        var msgs = Array.isArray(item.preview_messages) ? item.preview_messages : [];
        previewHtml = msgs.length
          ? msgs.map(function (m) {
              return '<div class="preview-turn"><span class="preview-role">' + escapeHtml(m.role) + '</span>' + escapeHtml(m.content || '') + '</div>';
            }).join('')
          : '<div class="preview-turn">No message preview available.</div>';
      }

      wrap.innerHTML =
        '<div class="archive-row">' +
          '<div class="archive-row-left">' +
            '<span class="provider-tag">' + escapeHtml(item.provider || 'other') + '</span>' +
            '<span class="archive-title">' + escapeHtml(item.title || 'Untitled') + '</span>' +
          '</div>' +
          '<div class="archive-row-right">' +
            '<span class="archive-meta">' + escapeHtml(countMeta) + '</span>' +
            (dbId ? '<button class="btn-ghost-danger" type="button">Delete</button>' : '') +
          '</div>' +
        '</div>' +
        '<div class="archive-preview">' + previewHtml + '</div>';

      var rowEl = wrap.querySelector('.archive-row');
      rowEl.addEventListener('click', function (ev) {
        if (ev.target && ev.target.closest && ev.target.closest('.btn-ghost-danger')) return;
        wrap.classList.toggle('open');
      });

      var delBtn = wrap.querySelector('.btn-ghost-danger');
      if (delBtn && dbId) {
        delBtn.addEventListener('click', function (ev) {
          ev.stopPropagation();
          deleteExternalThread(dbId);
        });
      }

      listEl.appendChild(wrap);
    });
  }

  function deleteExternalThread(threadId) {
    fetch('/api/memory/threads/' + encodeURIComponent(threadId), { method: 'DELETE' })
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

  function setInlineMsg(id, text, cls) {
    var el = qs(id);
    if (!el) return;
    el.textContent = text || '';
    el.className = 'inline-msg ' + (cls || '');
  }

  function populateModelSelect(selectEl, models, selected) {
    selectEl.innerHTML = '';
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
    var map = { general: 'General', keys: 'Keys', voice: 'Voice', data: 'Data' };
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
      cad_api: Boolean(qs('plug_cad_api').checked),
      mcp_client: Boolean(qs('plug_mcp_client').checked),
      gestures: Boolean(qs('plug_gestures').checked),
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
    qs('setUserName').value = s.user_name || '';
    qs('setUserContext').value = s.user_context || '';
    setDefaultMode(s.default_mode || 'cloud');
    populateModelSelect(qs('setOllamaSelect'), models, s.ollama_model || 'qwen3.5:4b');
    qs('setOllamaCustom').value = s.ollama_model || 'qwen3.5:4b';
    qs('setDocRoot').value = s.doc_search_root || '';

    var voices = (data && data.offline_voices) || ['alba', 'marius', 'javert', 'jean', 'fantine', 'cosette', 'eponine', 'azelma'];
    var vSel = qs('setOfflineVoice');
    vSel.innerHTML = '';
    voices.forEach(function (v) {
      var o = document.createElement('option');
      o.value = v;
      o.textContent = v;
      vSel.appendChild(o);
    });
    vSel.value = s.offline_tts_voice || 'alba';
    qs('setOfflineStt').value = s.offline_stt_model || 'base.en';
    qs('setSpeakTextReplies').checked = Boolean(s.speak_offline_text_replies);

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
      if (cb) cb.checked = plugs[k] !== false;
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

    populateModelSelect(qs('wizOllamaSelect'), models, s.ollama_model || 'qwen3.5:4b');
    if (data && data.needs_setup) {
      qs('onboardingView').classList.remove('hidden');
    } else {
      qs('onboardingView').classList.add('hidden');
    }
  }

  function loadSettingsState() {
    fetch('/api/settings')
      .then(function (r) { return r.json(); })
      .then(applySettingsResponse)
      .catch(function () {});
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
    fetch('/api/settings/factory_reset', { method: 'POST' })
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
    fetch('/api/settings/test', {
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
    fetch('/api/settings', {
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
    var body = {
      user_name: qs('setUserName').value.trim(),
      user_context: qs('setUserContext').value.trim(),
      default_mode: setDefaultModeVal,
      ollama_model: chosenModel,
      offline_tts_voice: qs('setOfflineVoice').value || 'alba',
      offline_stt_model: qs('setOfflineStt').value || 'base.en',
      speak_offline_text_replies: Boolean(qs('setSpeakTextReplies').checked),
      doc_search_root: qs('setDocRoot').value.trim(),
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
    fetch('/api/settings', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (res.ok) {
          applySettingsResponse(res);
          setInlineMsg(
            'saveMsg',
            res.restart_required ? 'Saved (restart Jarvis to apply module changes).' : 'Settings saved.',
            res.restart_required ? 'warn' : 'ok'
          );
        } else {
          setInlineMsg('saveMsg', res.error || 'Failed to save settings.', 'err');
        }
      })
      .catch(function () { setInlineMsg('saveMsg', 'Failed to save settings.', 'err'); });
  }

  // ── Command Palette (Ctrl+K) & Keyboard Shortcuts ────────────
  var COMMANDS = [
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
    list.innerHTML = '';
    paletteFiltered.forEach(function (cmd, idx) {
      var btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'palette-item' + (idx === paletteIndex ? ' selected' : '');
      btn.innerHTML = '<span>' + escapeHtml(cmd.label) + '</span><kbd>' + escapeHtml(cmd.hint) + '</kbd>';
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
      if (paletteOpen) {
        closeCommandPalette();
      } else if (inspectorOpen) {
        toggleInspector(false);
      }
    }
  });

  // ── WebSocket Connection ─────────────────────────────────────
  var banner = qs('banner');
  var bannerText = qs('bannerText');
  var ws = null;
  var backoff = 500;
  var MAX_BACKOFF = 16000;
  var reconnectTimer = null;

  function connect() {
    if (reconnectTimer) {
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
    if (ws) {
      ws.onclose = ws.onerror = null;
      try { ws.close(); } catch (e) {}
    }
    var proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
    ws = new WebSocket(proto + '//' + location.host + '/ws/telemetry');

    ws.onopen = function () {
      backoff = 500;
      banner.classList.remove('visible');
    };

    ws.onmessage = function (ev) {
      try {
        var msg = JSON.parse(ev.data);
        if (msg.type === 'telemetry') {
          applyTelemetry(msg.data);
        } else if (msg.type === 'state') {
          applyState(msg.state, msg.muted, currentOfflineMode);
        } else if (msg.type === 'logs_init' && Array.isArray(msg.logs)) {
          streamEl.innerHTML = '';
          clearChatView();
          msg.logs.slice(-60).forEach(function (line) {
            processIncomingLog(line, true);
          });
        } else if (msg.type === 'log' && msg.line) {
          processIncomingLog(msg.line, false);
        } else if (msg.type === 'tool_event') {
          addOrUpdateToolRow(msg.tool, msg.status, msg.duration_ms);
        } else if (msg.type === 'local_reply' && msg.text) {
          finalizeAssistantTurn('Local · Qwen', msg.text, false);
        }
      } catch (e) {}
    };

    ws.onerror = function () {
      try { ws.close(); } catch (e) {}
    };

    ws.onclose = function () {
      banner.classList.add('visible');
      bannerText.textContent = 'Backend offline — reconnecting in ' + (backoff / 1000).toFixed(1) + 's...';
      if (!reconnectTimer) {
        reconnectTimer = setTimeout(function () {
          reconnectTimer = null;
          backoff = Math.min(backoff * 1.6, MAX_BACKOFF);
          connect();
          loadSettingsState();
        }, backoff);
      }
    };
  }

  // Expose inline handlers
  window.switchView = switchView;
  window.toggleSidebar = toggleSidebar;
  window.toggleInspector = toggleInspector;
  window.toggleCompactMode = toggleCompactMode;
  window.toggleFullscreen = toggleFullscreen;
  window.toggleModules = toggleModules;
  window.toggleDebugStream = toggleDebugStream;
  window.openCommandPalette = openCommandPalette;
  window.closeCommandPalette = closeCommandPalette;
  window.action = action;
  window.setBrainMode = setBrainMode;
  window.sendCmd = sendCmd;
  window.useStarter = useStarter;
  window.loadProcedures = loadProcedures;
  window.renderProcedures = renderProcedures;
  window.loadMemoryStats = loadMemoryStats;
  window.refreshMemoryWorkspace = refreshMemoryWorkspace;
  window.copyBridgeToken = copyBridgeToken;
  window.rotateBridgeToken = rotateBridgeToken;
  window.openExtensionFolder = openExtensionFolder;
  window.triggerImportPicker = triggerImportPicker;
  window.handleImportFileInput = handleImportFileInput;
  window.setMemoryProviderFilter = setMemoryProviderFilter;
  window.onMemorySearchInput = onMemorySearchInput;
  window.switchSettingsPane = switchSettingsPane;
  window.setWizMode = setWizMode;
  window.setDefaultMode = setDefaultMode;
  window.syncCustomModelInput = syncCustomModelInput;
  window.markRestartNote = markRestartNote;
  window.testConn = testConn;
  window.clearKey = clearKey;
  window.loadOAuthFile = loadOAuthFile;
  window.triggerFactoryReset = triggerFactoryReset;
  window.finishSetup = finishSetup;
  window.saveSettingsForm = saveSettingsForm;

  connect();
  loadSettingsState();
})();
