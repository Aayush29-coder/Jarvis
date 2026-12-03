'use strict';

(function () {
  function qs(id) {
    return document.getElementById(id);
  }

  function setMsg(text, cls) {
    const el = qs('feedbackMsg');
    el.textContent = text || '';
    el.className = 'msg ' + (cls || '');
  }

  function setGeminiAppMsg(text, cls) {
    const el = qs('geminiAppStatus');
    el.textContent = text || '';
    el.className = 'msg ' + (cls || '');
  }

  function formatProviderLabel(prov, fallbackUrl) {
    const p = String(prov || '').toLowerCase();
    if (p === 'chatgpt') return 'ChatGPT';
    if (p === 'claude') return 'Claude';
    if (p === 'gemini') return 'Gemini';
    const u = String(fallbackUrl || '').toLowerCase();
    if (u.includes('chatgpt.com') || u.includes('chat.openai.com')) return 'ChatGPT';
    if (u.includes('claude.ai')) return 'Claude';
    if (u.includes('gemini.google.com') || u.includes('myactivity.google.com')) return 'Gemini';
    return p || 'Page';
  }

  function isSupportedUrl(url) {
    const u = String(url || '').toLowerCase();
    return (
      u.startsWith('https://chatgpt.com/') ||
      u.startsWith('https://chat.openai.com/') ||
      u.startsWith('https://claude.ai/') ||
      u.startsWith('https://gemini.google.com/') ||
      u.startsWith('https://myactivity.google.com/product/gemini')
    );
  }

  function formatShortTime(iso) {
    if (!iso) return 'Never';
    try {
      const d = new Date(iso);
      return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    } catch (e) {
      return String(iso).slice(11, 16) || 'Synced';
    }
  }

  function applyPingStatus(res) {
    const pill = qs('statusPill');
    const txt = qs('statusText');
    const queued = Number((res && res.queued) || 0);
    const synced = Number((res && res.syncedCount) || 0);
    const lastSync = (res && res.lastSyncAt) || '';

    qs('syncedLabel').textContent = `Synced: ${synced} turns`;
    qs('lastSyncLabel').textContent = formatShortTime(lastSync);

    if (res && res.lastGeminiAppSyncResult) {
      const low = String(res.lastGeminiAppSyncResult).toLowerCase();
      const cls =
        low.includes('sign in') || low.includes('error') || low.includes('failed') || low.includes('timed out')
          ? 'err'
          : (low.includes('synced') ? 'ok' : '');
      setGeminiAppMsg(`Gemini App: ${res.lastGeminiAppSyncResult}`, cls);
    }

    if (!res || res.status === 'not_paired') {
      pill.className = 'status-pill warn';
      txt.textContent = 'Not Paired';
    } else if (res.status === 'invalid_token') {
      pill.className = 'status-pill err';
      txt.textContent = 'Invalid Token';
    } else if (res.status === 'connected') {
      pill.className = 'status-pill ok';
      txt.textContent = queued > 0 ? `Connected (${queued} queued)` : 'Connected to Jarvis';
    } else {
      pill.className = 'status-pill warn';
      txt.textContent = queued > 0 ? `Jarvis Offline (${queued} queued)` : 'Jarvis Offline';
    }
  }

  function pingBackground(overrides) {
    return new Promise((resolve) => {
      chrome.runtime.sendMessage({ type: 'PING_JARVIS', payload: overrides }, (res) => {
        if (chrome.runtime.lastError) {
          resolve({
            ok: false,
            status: 'offline',
            queued: 0,
            syncedCount: 0,
            lastSyncAt: '',
            lastError: chrome.runtime.lastError.message
          });
          return;
        }
        resolve(res);
      });
    });
  }

  async function loadPopupState() {
    const stored = await chrome.storage.local.get([
      'jarvisUrl',
      'bridgeToken',
      'enabled',
      'syncGeminiAppEnabled',
      'siteFilters',
      'syncedCount',
      'lastSyncAt',
      'lastGeminiAppSyncAt',
      'lastGeminiAppSyncResult',
      'pendingQueue'
    ]);

    qs('jarvisUrl').value = stored.jarvisUrl || 'http://127.0.0.1:8000';
    qs('bridgeToken').value = stored.bridgeToken || '';
    qs('enabledToggle').checked = stored.enabled !== false;
    qs('geminiAppToggle').checked = stored.syncGeminiAppEnabled !== false;

    const sf = stored.siteFilters || {};
    qs('siteChatgpt').checked = sf.chatgpt !== false;
    qs('siteClaude').checked = sf.claude !== false;
    qs('siteGemini').checked = sf.gemini !== false;

    const ping = await pingBackground();
    applyPingStatus(ping);
  }

  async function saveAndTest() {
    const url = (qs('jarvisUrl').value || 'http://127.0.0.1:8000').trim().replace(/\/+$/, '');
    const token = (qs('bridgeToken').value || '').trim();
    const enabled = Boolean(qs('enabledToggle').checked);
    const syncGeminiAppEnabled = Boolean(qs('geminiAppToggle').checked);
    const siteFilters = {
      chatgpt: Boolean(qs('siteChatgpt').checked),
      claude: Boolean(qs('siteClaude').checked),
      gemini: Boolean(qs('siteGemini').checked)
    };

    if (!/^https?:\/\/(127\.0\.0\.1|localhost)(:\d+)?$/i.test(url)) {
      setMsg('Only 127.0.0.1 or localhost URLs are allowed.', 'err');
      return;
    }

    await chrome.storage.local.set({
      jarvisUrl: url,
      bridgeToken: token,
      enabled,
      syncGeminiAppEnabled,
      siteFilters
    });
    setMsg('Testing connection...', '');

    const ping = await pingBackground({ jarvisUrl: url, bridgeToken: token });
    applyPingStatus(ping);
    if (ping && ping.ok) {
      setMsg('Paired & connected.', 'ok');
      chrome.runtime.sendMessage({ type: 'FLUSH_NOW' }, () => {});
    } else if (ping && ping.status === 'invalid_token') {
      setMsg('Invalid pairing token.', 'err');
    } else if (ping && ping.status === 'not_paired') {
      setMsg('Paste your pairing token to connect.', 'err');
    } else {
      setMsg('Saved. Jarvis is currently offline.', '');
    }
  }

  async function saveToggleState() {
    await chrome.storage.local.set({
      enabled: Boolean(qs('enabledToggle').checked),
      syncGeminiAppEnabled: Boolean(qs('geminiAppToggle').checked),
      siteFilters: {
        chatgpt: Boolean(qs('siteChatgpt').checked),
        claude: Boolean(qs('siteClaude').checked),
        gemini: Boolean(qs('siteGemini').checked)
      }
    });
  }

  function sendTabManualSync(tabId) {
    return new Promise((resolve) => {
      chrome.tabs.sendMessage(tabId, { type: 'MANUAL_SYNC' }, (res) => {
        if (chrome.runtime.lastError) {
          resolve({ __sendErr: chrome.runtime.lastError.message });
          return;
        }
        resolve(res);
      });
    });
  }

  async function syncCurrentTabNow() {
    setMsg('Syncing current tab...', '');
    chrome.tabs.query({ active: true, currentWindow: true }, async (tabs) => {
      const tab = tabs && tabs[0];
      if (!tab || tab.id == null) {
        setMsg('No active tab found.', 'err');
        return;
      }

      let res = await sendTabManualSync(tab.id);
      if (res && res.__sendErr) {
        if (isSupportedUrl(tab.url)) {
          try {
            await chrome.scripting.executeScript({ target: { tabId: tab.id }, files: ['content.js'] });
            res = await sendTabManualSync(tab.id);
          } catch (injErr) {
            setMsg(`Injection failed: ${injErr && injErr.message ? injErr.message : String(injErr)}`, 'err');
            return;
          }
        }
      }

      if (res && res.__sendErr) {
        chrome.runtime.sendMessage({ type: 'FLUSH_NOW' }, async () => {
          const ping = await pingBackground();
          applyPingStatus(ping);
          setMsg(`Tab listener unavailable (${res.__sendErr}). Open ChatGPT, Claude, or Gemini.`, '');
        });
        return;
      }

      const ping = await pingBackground();
      applyPingStatus(ping);

      if (!res) {
        setMsg('Empty response from page content script.', 'err');
        return;
      }

      const label = formatProviderLabel(res.provider, tab.url);
      const domNodes = Number(res.domNodesFound || 0);
      const extracted = Number(res.extractedTurns || 0);
      const inserted = Number(res.inserted || 0);
      const skipped = Number(res.skipped || 0);

      if (res.authError || res.status === 401) {
        setMsg(`${label}: Auth error (HTTP 401) — check Pairing Token.`, 'err');
      } else if (res.error) {
        setMsg(`${label}: ${res.error}`, 'err');
      } else if (res.queued) {
        setMsg(`${label}: ${extracted} turns found (Jarvis offline — queued).`, '');
      } else if (res.skippedFlag) {
        setMsg(`${label}: ${extracted} turns found (sync paused or unpaired).`, '');
      } else if (extracted === 0) {
        setMsg(`${label}: ${domNodes} DOM nodes found, 0 turns extracted.`, '');
      } else if (res.ok) {
        setMsg(`${label}: ${extracted} turns found (${inserted} new, ${skipped} skipped)`, 'ok');
      } else {
        setMsg(`${label}: Sync failed (${res.status || 'error'}).`, 'err');
      }
    });
  }

  function syncGeminiAppNow() {
    setGeminiAppMsg('Syncing Gemini App History...', '');
    qs('syncGeminiAppBtn').disabled = true;
    chrome.runtime.sendMessage({ type: 'SYNC_GEMINI_APP_HISTORY' }, async (res) => {
      const lastErr = chrome.runtime.lastError ? chrome.runtime.lastError.message : '';
      qs('syncGeminiAppBtn').disabled = false;
      const ping = await pingBackground();
      applyPingStatus(ping);

      if (lastErr) {
        setGeminiAppMsg(`Service worker error: ${lastErr}`, 'err');
        return;
      }
      if (!res) {
        setGeminiAppMsg('Service worker returned an empty reply.', 'err');
        return;
      }
      if (res.needsLogin) {
        setGeminiAppMsg('Sign in to myactivity.google.com first', 'err');
      } else if (res.ok) {
        setGeminiAppMsg(`Synced ${res.inserted || 0} new turns (${res.skipped || 0} skipped)`, 'ok');
      } else {
        setGeminiAppMsg(res.error || res.message || 'Gemini App sync failed.', 'err');
      }
    });
  }

  qs('saveBtn').addEventListener('click', saveAndTest);
  qs('syncTabBtn').addEventListener('click', syncCurrentTabNow);
  qs('syncGeminiAppBtn').addEventListener('click', syncGeminiAppNow);
  ['enabledToggle', 'geminiAppToggle', 'siteChatgpt', 'siteClaude', 'siteGemini'].forEach((id) => {
    qs(id).addEventListener('change', saveToggleState);
  });

  loadPopupState();
})();
