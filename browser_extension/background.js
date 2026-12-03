'use strict';

const DEFAULT_STATE = {
  jarvisUrl: 'http://127.0.0.1:8000',
  bridgeToken: '',
  enabled: true,
  syncGeminiAppEnabled: true,
  siteFilters: {
    chatgpt: true,
    claude: true,
    gemini: true
  },
  syncedCount: 0,
  lastSyncAt: '',
  lastGeminiAppSyncAt: '',
  lastGeminiAppSyncResult: '',
  pendingQueue: []
};

const QUEUE_ALARM_NAME = 'flush_queue';
const GEMINI_APP_ALARM_NAME = 'sync_gemini_app';
const GEMINI_ACTIVITY_URL = 'https://myactivity.google.com/product/gemini';
const MAX_QUEUE_ITEMS = 200;
const FETCH_TIMEOUT_MS = 3000;
const GEMINI_BG_TIMEOUT_MS = 12000;

function normalizeBaseUrl(raw) {
  const trimmed = String(raw || DEFAULT_STATE.jarvisUrl).trim().replace(/\/+$/, '');
  if (/^https?:\/\/(127\.0\.0\.1|localhost)(:\d+)?$/i.test(trimmed)) {
    return trimmed;
  }
  return DEFAULT_STATE.jarvisUrl;
}

async function getConfigState() {
  const stored = await chrome.storage.local.get(Object.keys(DEFAULT_STATE));
  return {
    jarvisUrl: normalizeBaseUrl(stored.jarvisUrl),
    bridgeToken: String(stored.bridgeToken || '').trim(),
    enabled: stored.enabled !== false,
    syncGeminiAppEnabled: stored.syncGeminiAppEnabled !== false,
    siteFilters: Object.assign({}, DEFAULT_STATE.siteFilters, stored.siteFilters || {}),
    syncedCount: Number(stored.syncedCount || 0),
    lastSyncAt: String(stored.lastSyncAt || ''),
    lastGeminiAppSyncAt: String(stored.lastGeminiAppSyncAt || ''),
    lastGeminiAppSyncResult: String(stored.lastGeminiAppSyncResult || ''),
    pendingQueue: Array.isArray(stored.pendingQueue) ? stored.pendingQueue : []
  };
}

function ensureAlarms() {
  try {
    chrome.alarms.create(QUEUE_ALARM_NAME, { periodInMinutes: 2 });
    chrome.alarms.create(GEMINI_APP_ALARM_NAME, { periodInMinutes: 30 });
  } catch (e) {}
}

chrome.runtime.onInstalled.addListener(async () => {
  const existing = await chrome.storage.local.get(Object.keys(DEFAULT_STATE));
  const patch = {};
  for (const [k, v] of Object.entries(DEFAULT_STATE)) {
    if (existing[k] === undefined) {
      patch[k] = v;
    }
  }
  if (Object.keys(patch).length > 0) {
    await chrome.storage.local.set(patch);
  }
  ensureAlarms();
});

chrome.runtime.onStartup.addListener(() => {
  ensureAlarms();
  flushPendingQueue().catch(() => {});
});

chrome.alarms.onAlarm.addListener((alarm) => {
  if (!alarm) return;
  if (alarm.name === QUEUE_ALARM_NAME) {
    flushPendingQueue().catch(() => {});
  } else if (alarm.name === GEMINI_APP_ALARM_NAME) {
    getConfigState()
      .then((s) => {
        if (s.enabled && s.syncGeminiAppEnabled && s.bridgeToken) {
          return syncGeminiAppHistory();
        }
      })
      .catch(() => {});
  }
});

function mergeIntoQueue(queue, item) {
  const next = Array.isArray(queue) ? queue.slice() : [];
  const provider = String(item.provider || '').toLowerCase();
  const threadId = String(item.thread_id || '');
  const incomingMsgs = Array.isArray(item.messages) ? item.messages : [];
  if (!provider || !threadId || !incomingMsgs.length) {
    return next;
  }

  const msgFingerprint = (m) => `${m.role || ''}::${String(m.content || '').trim()}`;
  const existingIdx = next.findIndex(
    (q) => q && q.provider === provider && q.thread_id === threadId
  );

  if (existingIdx !== -1) {
    const target = Object.assign({}, next[existingIdx]);
    const existingMsgs = Array.isArray(target.messages) ? target.messages.slice() : [];
    const seen = new Set(existingMsgs.map(msgFingerprint));
    for (const m of incomingMsgs) {
      const fp = msgFingerprint(m);
      if (!seen.has(fp)) {
        seen.add(fp);
        existingMsgs.push(m);
      }
    }
    target.title = item.title || target.title || '';
    target.url = item.url || target.url || '';
    target.messages = existingMsgs;
    next.splice(existingIdx, 1);
    next.push(target);
  } else {
    const seen = new Set();
    const deduped = [];
    for (const m of incomingMsgs) {
      const fp = msgFingerprint(m);
      if (!seen.has(fp)) {
        seen.add(fp);
        deduped.push(m);
      }
    }
    next.push({
      provider,
      thread_id: threadId,
      title: String(item.title || ''),
      url: String(item.url || ''),
      messages: deduped
    });
  }

  while (next.length > MAX_QUEUE_ITEMS) {
    next.shift();
  }
  return next;
}

async function postIngest(baseUrl, token, payload) {
  const resp = await fetch(`${baseUrl}/api/memory/ingest`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'X-Jarvis-Bridge-Token': token
    },
    body: JSON.stringify({
      provider: payload.provider,
      thread_id: payload.thread_id,
      title: payload.title || '',
      url: payload.url || '',
      messages: payload.messages || []
    }),
    signal: AbortSignal.timeout(FETCH_TIMEOUT_MS)
  });

  if (resp.status === 401) {
    return { ok: false, authError: true, status: 401 };
  }
  if (!resp.ok) {
    return { ok: false, status: resp.status };
  }
  const data = await resp.json().catch(() => ({}));
  return {
    ok: Boolean(data && data.ok !== false),
    inserted: Number((data && data.inserted) || 0),
    skipped: Number((data && data.skipped) || 0)
  };
}

let flushInFlight = false;

async function flushPendingQueue() {
  if (flushInFlight) {
    return { ok: true, busy: true };
  }
  flushInFlight = true;
  try {
    const state = await getConfigState();
    if (!state.enabled || !state.bridgeToken || !state.pendingQueue.length) {
      return {
        ok: true,
        flushed: 0,
        remaining: state.pendingQueue.length
      };
    }

    const remaining = [];
    let totalInserted = 0;
    let totalFlushedItems = 0;
    let offlineHit = false;

    for (let i = 0; i < state.pendingQueue.length; i++) {
      const item = state.pendingQueue[i];
      if (offlineHit) {
        remaining.push(item);
        continue;
      }
      try {
        const res = await postIngest(state.jarvisUrl, state.bridgeToken, item);
        if (res.authError) {
          remaining.push(item);
          for (let j = i + 1; j < state.pendingQueue.length; j++) {
            remaining.push(state.pendingQueue[j]);
          }
          await chrome.storage.local.set({ pendingQueue: remaining });
          return { ok: false, authError: true, flushed: totalFlushedItems, remaining: remaining.length };
        }
        if (res.ok) {
          totalInserted += res.inserted || 0;
          totalFlushedItems += 1;
        } else {
          offlineHit = true;
          remaining.push(item);
        }
      } catch (e) {
        offlineHit = true;
        remaining.push(item);
      }
    }

    const patch = { pendingQueue: remaining };
    if (totalInserted > 0) {
      patch.syncedCount = state.syncedCount + totalInserted;
      patch.lastSyncAt = new Date().toISOString();
    }
    await chrome.storage.local.set(patch);
    return {
      ok: !offlineHit,
      flushed: totalFlushedItems,
      inserted: totalInserted,
      remaining: remaining.length
    };
  } finally {
    flushInFlight = false;
  }
}

async function handleIngestTurns(payload) {
  const state = await getConfigState();
  const provider = String((payload && payload.provider) || '').toLowerCase();
  if (!state.enabled || !state.bridgeToken) {
    return { ok: true, skipped: true, reason: 'disabled_or_unpaired' };
  }
  if (state.siteFilters[provider] === false) {
    return { ok: true, skipped: true, reason: 'site_disabled' };
  }
  if (!payload || !payload.thread_id || !Array.isArray(payload.messages) || !payload.messages.length) {
    return { ok: true, skipped: true, reason: 'empty_payload' };
  }

  try {
    const res = await postIngest(state.jarvisUrl, state.bridgeToken, payload);
    if (res.authError) {
      return { ok: false, authError: true, status: 401, error: 'Invalid pairing token (HTTP 401)' };
    }
    if (!res.ok) {
      const err = new Error(`HTTP ${res.status || 'error'}`);
      err.httpStatus = res.status || 0;
      throw err;
    }

    const patch = {};
    if (res.inserted > 0) {
      patch.syncedCount = state.syncedCount + res.inserted;
      patch.lastSyncAt = new Date().toISOString();
    }
    if (Object.keys(patch).length > 0) {
      await chrome.storage.local.set(patch);
    }

    if (state.pendingQueue.length > 0) {
      flushPendingQueue().catch(() => {});
    }

    return { ok: true, inserted: res.inserted, skipped: res.skipped };
  } catch (err) {
    const updatedQueue = mergeIntoQueue(state.pendingQueue, payload);
    await chrome.storage.local.set({ pendingQueue: updatedQueue });
    ensureAlarms();
    return { ok: false, queued: true, queueLength: updatedQueue.length };
  }
}

async function handlePingJarvis(overrides) {
  const state = await getConfigState();
  const baseUrl = normalizeBaseUrl((overrides && overrides.jarvisUrl) || state.jarvisUrl);
  const token = String((overrides && overrides.bridgeToken !== undefined) ? overrides.bridgeToken : state.bridgeToken).trim();

  if (!token) {
    return {
      ok: false,
      status: 'not_paired',
      queued: state.pendingQueue.length,
      syncedCount: state.syncedCount,
      lastSyncAt: state.lastSyncAt,
      lastGeminiAppSyncAt: state.lastGeminiAppSyncAt,
      lastGeminiAppSyncResult: state.lastGeminiAppSyncResult
    };
  }

  try {
    const resp = await fetch(`${baseUrl}/api/memory/bridge-ping`, {
      method: 'GET',
      headers: {
        'X-Jarvis-Bridge-Token': token
      },
      signal: AbortSignal.timeout(FETCH_TIMEOUT_MS)
    });

    if (resp.status === 401) {
      return {
        ok: false,
        status: 'invalid_token',
        queued: state.pendingQueue.length,
        syncedCount: state.syncedCount,
        lastSyncAt: state.lastSyncAt,
        lastGeminiAppSyncAt: state.lastGeminiAppSyncAt,
        lastGeminiAppSyncResult: state.lastGeminiAppSyncResult
      };
    }
    if (!resp.ok) {
      throw new Error(`HTTP ${resp.status}`);
    }
    const data = await resp.json().catch(() => ({}));
    return {
      ok: true,
      status: 'connected',
      queued: state.pendingQueue.length,
      syncedCount: state.syncedCount,
      lastSyncAt: state.lastSyncAt,
      lastGeminiAppSyncAt: state.lastGeminiAppSyncAt,
      lastGeminiAppSyncResult: state.lastGeminiAppSyncResult,
      remoteThreads: Number((data && data.total_threads) || 0),
      remoteMessages: Number((data && data.total_messages) || 0)
    };
  } catch (err) {
    return {
      ok: false,
      status: 'offline',
      queued: state.pendingQueue.length,
      syncedCount: state.syncedCount,
      lastSyncAt: state.lastSyncAt,
      lastGeminiAppSyncAt: state.lastGeminiAppSyncAt,
      lastGeminiAppSyncResult: state.lastGeminiAppSyncResult
    };
  }
}

let geminiActivitySyncRunning = false;

function waitForTabComplete(tabId, deadlineMs) {
  return new Promise((resolve, reject) => {
    let settled = false;
    let timer = null;

    function onUpdated(updatedId, changeInfo, tab) {
      if (updatedId !== tabId) return;
      const url = String((tab && tab.url) || '').toLowerCase();
      if (changeInfo.status === 'complete' && url && !url.startsWith('about:')) {
        finish(null, tab);
      }
    }

    function finish(err, tab) {
      if (settled) return;
      settled = true;
      try { chrome.tabs.onUpdated.removeListener(onUpdated); } catch (e) {}
      if (timer) clearTimeout(timer);
      if (err) reject(err);
      else resolve(tab);
    }

    const remaining = Math.max(500, deadlineMs - Date.now());
    timer = setTimeout(() => {
      finish(new Error('Timed out waiting for myactivity.google.com to load'));
    }, remaining);

    chrome.tabs.onUpdated.addListener(onUpdated);
    chrome.tabs.get(tabId, (tab) => {
      if (chrome.runtime.lastError) {
        finish(new Error(chrome.runtime.lastError.message));
        return;
      }
      const url = String((tab && tab.url) || '').toLowerCase();
      if (tab && tab.status === 'complete' && url && !url.startsWith('about:')) {
        finish(null, tab);
      }
    });
  });
}

function sendTabMessageWithTimeout(tabId, message, timeoutMs) {
  return new Promise((resolve, reject) => {
    let settled = false;
    const timer = setTimeout(() => {
      if (!settled) {
        settled = true;
        reject(new Error('Timed out scraping Gemini activity page'));
      }
    }, Math.max(500, timeoutMs));

    chrome.tabs.sendMessage(tabId, message, (res) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      if (chrome.runtime.lastError) {
        reject(new Error(chrome.runtime.lastError.message));
        return;
      }
      resolve(res);
    });
  });
}

async function syncGeminiAppHistory() {
  if (geminiActivitySyncRunning) {
    return { ok: false, busy: true, error: 'Gemini App sync already running.' };
  }

  const state = await getConfigState();
  if (!state.bridgeToken) {
    const msg = 'Pair extension with Jarvis token first.';
    await chrome.storage.local.set({
      lastGeminiAppSyncAt: new Date().toISOString(),
      lastGeminiAppSyncResult: msg
    });
    return { ok: false, notPaired: true, error: msg, message: msg };
  }

  geminiActivitySyncRunning = true;
  let tabId = null;
  const deadline = Date.now() + GEMINI_BG_TIMEOUT_MS;

  try {
    const tab = await chrome.tabs.create({ url: GEMINI_ACTIVITY_URL, active: false });
    tabId = tab && tab.id != null ? tab.id : null;
    if (tabId == null) {
      throw new Error('Could not open background activity tab.');
    }

    const loadedTab = await waitForTabComplete(tabId, deadline);
    const loadedUrl = String((loadedTab && loadedTab.url) || '').toLowerCase();
    if (loadedUrl.includes('accounts.google.com') || loadedUrl.includes('servicelogin')) {
      const msg = 'Sign in to myactivity.google.com first';
      await chrome.storage.local.set({
        lastGeminiAppSyncAt: new Date().toISOString(),
        lastGeminiAppSyncResult: msg
      });
      return { ok: false, needsLogin: true, message: msg };
    }

    const remaining = Math.max(1500, deadline - Date.now());
    let res;
    try {
      res = await sendTabMessageWithTimeout(tabId, { type: 'SCRAPE_ACTIVITY_ONCE' }, remaining);
    } catch (firstErr) {
      const errText = String((firstErr && firstErr.message) || firstErr || '');
      if (errText.includes('Receiving end does not exist') || errText.includes('Could not establish connection')) {
        await chrome.scripting.executeScript({ target: { tabId }, files: ['content.js'] });
        const rem2 = Math.max(1500, deadline - Date.now());
        res = await sendTabMessageWithTimeout(tabId, { type: 'SCRAPE_ACTIVITY_ONCE' }, rem2);
      } else {
        throw firstErr;
      }
    }

    const nowIso = new Date().toISOString();
    if (res && res.needsLogin) {
      const msg = 'Sign in to myactivity.google.com first';
      await chrome.storage.local.set({
        lastGeminiAppSyncAt: nowIso,
        lastGeminiAppSyncResult: msg
      });
      return { ok: false, needsLogin: true, message: msg };
    }

    const extracted = Number((res && res.extractedTurns) || 0);
    const inserted = Number((res && res.inserted) || 0);
    const skipped = Number((res && res.skipped) || 0);
    let summary;
    if (res && res.ok) {
      summary = `Synced ${inserted} new turns (${skipped} skipped)`;
    } else {
      summary = (res && res.error) || 'Gemini App sync finished with errors.';
    }

    await chrome.storage.local.set({
      lastGeminiAppSyncAt: nowIso,
      lastGeminiAppSyncResult: summary
    });

    return {
      ok: Boolean(res && res.ok),
      extractedTurns: extracted,
      inserted,
      skipped,
      needsLogin: false,
      message: summary
    };
  } catch (err) {
    const msg = String((err && err.message) || err || 'Gemini App sync failed');
    await chrome.storage.local.set({
      lastGeminiAppSyncAt: new Date().toISOString(),
      lastGeminiAppSyncResult: msg
    });
    return { ok: false, error: msg, message: msg };
  } finally {
    if (tabId != null) {
      try {
        await chrome.tabs.remove(tabId);
      } catch (e) {}
    }
    geminiActivitySyncRunning = false;
  }
}

// Plain synchronous outer listener returning true for async handlers
chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  if (!message || !message.type) {
    return false;
  }

  if (message.type === 'INGEST_TURNS') {
    (async () => {
      try {
        const res = await handleIngestTurns(message.payload);
        sendResponse(res);
      } catch (err) {
        sendResponse({ ok: false, error: String((err && err.message) || err) });
      }
    })();
    return true;
  }

  if (message.type === 'PING_JARVIS') {
    (async () => {
      try {
        const res = await handlePingJarvis(message.payload);
        sendResponse(res);
      } catch (err) {
        sendResponse({ ok: false, status: 'offline', error: String((err && err.message) || err) });
      }
    })();
    return true;
  }

  if (message.type === 'FLUSH_NOW') {
    (async () => {
      try {
        const res = await flushPendingQueue();
        sendResponse(res);
      } catch (err) {
        sendResponse({ ok: false, error: String((err && err.message) || err) });
      }
    })();
    return true;
  }

  if (message.type === 'SYNC_GEMINI_APP_HISTORY') {
    (async () => {
      try {
        const res = await syncGeminiAppHistory();
        sendResponse(res || { ok: false, error: 'Empty sync result' });
      } catch (err) {
        sendResponse({ ok: false, error: String((err && err.message) || err) });
      }
    })();
    return true;
  }

  return false;
});
