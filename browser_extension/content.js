(function () {
  'use strict';

  if (globalThis.__jarvisMemoryBridgeLoaded) return;
  globalThis.__jarvisMemoryBridgeLoaded = true;

  const DEBOUNCE_MS = 2500;
  const ROUTE_POLL_MS = 1000;

  function detectContext() {
    const host = (location.hostname || '').trim().toLowerCase();
    const path = (location.pathname || '/').trim();
    if (
      host === 'chatgpt.com' ||
      host.endsWith('.chatgpt.com') ||
      host === 'chat.openai.com' ||
      host.endsWith('.chat.openai.com')
    ) {
      return { provider: 'chatgpt', isActivity: false };
    }
    if (host === 'claude.ai' || host.endsWith('.claude.ai')) {
      return { provider: 'claude', isActivity: false };
    }
    if (host === 'gemini.google.com' || host.endsWith('.gemini.google.com')) {
      return { provider: 'gemini', isActivity: false };
    }
    if (host === 'myactivity.google.com' && path.toLowerCase().startsWith('/product/gemini')) {
      return { provider: 'gemini', isActivity: true };
    }
    return { provider: '', isActivity: false };
  }

  const CTX = detectContext();
  const PROVIDER = CTX.provider;
  const IS_GEMINI_ACTIVITY = CTX.isActivity;
  if (!PROVIDER) return;

  function fnv1a(str) {
    let h = 0x811c9dc5;
    for (let i = 0; i < str.length; i++) {
      h ^= str.charCodeAt(i);
      h = Math.imul(h, 0x01000193);
    }
    return (h >>> 0).toString(16).padStart(8, '0');
  }

  function extractThreadId() {
    const path = location.pathname || '/';
    if (PROVIDER === 'chatgpt') {
      const mChat = path.match(/\/c\/([a-zA-Z0-9_-]+)/);
      if (mChat) return mChat[1];
      const mGpt = path.match(/\/g\/([a-zA-Z0-9_-]+)/);
      if (mGpt) return `gpt_${mGpt[1]}`;
    } else if (PROVIDER === 'claude') {
      const m = path.match(/\/chat\/([a-zA-Z0-9_-]+)/);
      if (m) return m[1];
    } else if (PROVIDER === 'gemini') {
      const m = path.match(/\/(?:app|gem\/[^/]+)\/([a-zA-Z0-9_-]+)/);
      if (m) return m[1];
    }
    return `${PROVIDER}_${fnv1a(path)}`;
  }

  function querySelectorAllDeep(selector, root) {
    const start = root || document;
    const found = [];
    const seen = new Set();

    function walk(scope) {
      if (!scope || !scope.querySelectorAll) return;
      scope.querySelectorAll(selector).forEach((el) => {
        if (!seen.has(el)) {
          seen.add(el);
          found.push(el);
        }
      });
      const all = scope.querySelectorAll('*');
      for (let i = 0; i < all.length; i++) {
        if (all[i].shadowRoot) {
          walk(all[i].shadowRoot);
        }
      }
    }

    walk(start);
    return found;
  }

  function querySelectorDeep(selector, root) {
    const list = querySelectorAllDeep(selector, root);
    return list.length ? list[0] : null;
  }

  function hasAnyShadowRoot(el) {
    if (!el) return false;
    if (el.shadowRoot) return true;
    const all = el.querySelectorAll ? el.querySelectorAll('*') : [];
    for (let i = 0; i < all.length; i++) {
      if (all[i].shadowRoot) return true;
    }
    return false;
  }

  function isJunkElement(node) {
    if (!node || node.nodeType !== Node.ELEMENT_NODE) return false;
    const tag = node.tagName.toLowerCase();
    if (tag === 'button' || tag === 'svg' || tag === 'nav' || tag === 'footer' || tag === 'script' || tag === 'style') {
      return true;
    }
    if (node.getAttribute('role') === 'button' || node.getAttribute('aria-hidden') === 'true') {
      return true;
    }
    if (node.classList && node.classList.contains('sr-only')) {
      return true;
    }
    const testId = (node.getAttribute('data-testid') || '').toLowerCase();
    if (testId.includes('action')) return true;
    const aria = node.getAttribute('aria-label') || '';
    if (/copy/i.test(aria) && tag !== 'div') return true;
    return false;
  }

  function extractDeepShadowText(rootEl) {
    const chunks = [];
    const BLOCK_TAGS = new Set(['P', 'DIV', 'LI', 'PRE', 'BR', 'H1', 'H2', 'H3', 'H4', 'H5', 'H6', 'TR', 'BLOCKQUOTE']);

    function walkNode(node) {
      if (!node) return;
      if (node.nodeType === Node.TEXT_NODE) {
        chunks.push(node.nodeValue || '');
        return;
      }
      if (node.nodeType !== Node.ELEMENT_NODE && node.nodeType !== Node.DOCUMENT_FRAGMENT_NODE) {
        return;
      }
      if (node.nodeType === Node.ELEMENT_NODE && isJunkElement(node)) {
        return;
      }
      const tag = node.tagName ? node.tagName.toUpperCase() : '';
      if (tag === 'BR') {
        chunks.push('\n');
        return;
      }
      if (node.shadowRoot) {
        walkNode(node.shadowRoot);
      }
      const children = node.childNodes || [];
      for (let i = 0; i < children.length; i++) {
        walkNode(children[i]);
      }
      if (tag && BLOCK_TAGS.has(tag)) {
        chunks.push('\n');
      }
    }

    walkNode(rootEl);
    return chunks.join('');
  }

  function cleanMessageLines(rawText) {
    return String(rawText || '')
      .split('\n')
      .map((line) => line.replace(/\s+$/g, ''))
      .filter((line) => {
        const trimmed = line.trim();
        if (!trimmed) return true;
        if (
          /^(Copy code|Copy|Edit|Retry|Regenerate|Share|Good response|Bad response|Show drafts|Memory updated|You said:|ChatGPT said:)$/i.test(
            trimmed
          )
        ) {
          return false;
        }
        return true;
      })
      .join('\n')
      .replace(/\n{3,}/g, '\n\n')
      .trim();
  }

  function extractCleanText(el) {
    if (!el) return '';
    if (hasAnyShadowRoot(el)) {
      const shadowTxt = cleanMessageLines(extractDeepShadowText(el));
      if (shadowTxt.length >= 1) return shadowTxt;
    }

    const clone = el.cloneNode(true);
    const junkSelectors = [
      'button',
      '[role="button"]',
      'svg',
      'nav',
      'footer',
      '.sr-only',
      '[aria-hidden="true"]',
      '[data-testid*="action"]',
      '[aria-label*="Copy"]'
    ];
    for (const sel of junkSelectors) {
      clone.querySelectorAll(sel).forEach((node) => node.remove());
    }
    const clonedTxt = cleanMessageLines(clone.innerText || clone.textContent || '');
    if (clonedTxt.length >= 1) return clonedTxt;

    return cleanMessageLines(el.innerText || el.textContent || '');
  }

  function pruneNestedElements(list) {
    const unique = Array.from(new Set(list));
    unique.sort((a, b) => {
      if (a === b) return 0;
      try {
        return a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1;
      } catch (e) {
        return 0;
      }
    });
    return unique.filter((node, idx) => {
      for (let i = 0; i < idx; i++) {
        if (unique[i].contains(node)) return false;
      }
      return true;
    });
  }

  function extractTitle(messages) {
    let raw = String(document.title || '').trim();
    raw = raw
      .replace(/\s*[-|]\s*(ChatGPT|Claude|Google Gemini|Gemini)\s*$/i, '')
      .trim();
    if (raw && !/^(ChatGPT|Claude|Gemini|New chat)$/i.test(raw)) {
      return raw.slice(0, 160);
    }
    const heading = document.querySelector('main h1, [data-testid="conversation-title"], .conversation-title');
    if (heading && heading.textContent && heading.textContent.trim()) {
      return heading.textContent.trim().slice(0, 160);
    }
    const firstUser = (messages || []).find((m) => m.role === 'user' && m.content);
    if (firstUser) {
      return firstUser.content.replace(/\s+/g, ' ').slice(0, 80);
    }
    return `${PROVIDER} chat`;
  }

  function extractChatGPT() {
    const out = [];

    // Tier 1: explicit [data-message-author-role]
    const roleNodes = pruneNestedElements(
      Array.from(document.querySelectorAll('[data-message-author-role]'))
    );
    if (roleNodes.length) {
      for (const el of roleNodes) {
        const role = (el.getAttribute('data-message-author-role') || '').trim().toLowerCase();
        if (role !== 'user' && role !== 'assistant') continue;

        let content = '';
        const preferred = el.querySelector('.markdown, .whitespace-pre-wrap, [data-message-id]');
        if (preferred) content = extractCleanText(preferred);
        if (content.length < 1) content = extractCleanText(el);
        if (content.length < 1) content = cleanMessageLines(el.innerText || el.textContent || '');
        if (content.length >= 1) out.push({ role, content });
      }
      if (out.length) return { domNodesFound: roleNodes.length, messages: out };
    }

    // Tier 2: conversation-turn / data-turn articles or containers
    const turnNodes = pruneNestedElements(
      Array.from(
        document.querySelectorAll('article[data-testid^="conversation-turn-"], [data-testid^="conversation-turn-"], [data-turn]')
      )
    );
    if (turnNodes.length) {
      for (const node of turnNodes) {
        const turnAttr = (node.getAttribute('data-turn') || '').trim().toLowerCase();
        const headingTxt = (node.querySelector('h5, h6, [class*="sr-only"]')?.textContent || '').toLowerCase();
        const rawPrefix = (node.innerText || node.textContent || '').slice(0, 48).toLowerCase();
        const hasUserClass = Boolean(
          node.matches('[class*="user-message"]') ||
          node.querySelector('[class*="user-message"], .bg-user-message')
        );
        const hasMd = Boolean(node.querySelector('.markdown, [class*="markdown"]'));

        let role = '';
        if (turnAttr === 'user' || headingTxt.includes('you said') || rawPrefix.startsWith('you said:') || hasUserClass) {
          role = 'user';
        } else if (turnAttr === 'assistant' || headingTxt.includes('chatgpt said') || rawPrefix.startsWith('chatgpt said:') || hasMd) {
          role = 'assistant';
        }
        if (!role) continue;

        const body = node.querySelector('.markdown, .whitespace-pre-wrap, [data-message-id]');
        let content = body ? extractCleanText(body) : '';
        if (content.length < 1) content = extractCleanText(node);
        if (content.length < 1) content = cleanMessageLines(node.innerText || node.textContent || '');
        if (content.length >= 1) out.push({ role, content });
      }
      if (out.length) return { domNodesFound: turnNodes.length, messages: out };
    }

    // Tier 3: Tailwind semantic class & structural fallback inside main (when attributes are omitted)
    const rootScope = document.querySelector('main') || document.body;
    if (!rootScope) return { domNodesFound: 0, messages: [] };

    const userCandidates = Array.from(
      rootScope.querySelectorAll('[class*="group/user-message"], [class*="bg-user-message"], [class*="user-message"]')
    );
    const asstCandidates = Array.from(
      rootScope.querySelectorAll('[class*="group/assistant-message"], [class*="agent-turn"], .markdown')
    ).filter((el) => !el.closest('[class*="user-message"], [class*="bg-user-message"]'));

    let combined = pruneNestedElements(userCandidates.concat(asstCandidates));
    if (combined.length) {
      for (const el of combined) {
        const cls = String(el.className || '');
        const isUser = /user-message/.test(cls) || Boolean(el.closest('[class*="user-message"]'));
        const role = isUser ? 'user' : 'assistant';
        const body = isUser ? (el.querySelector('.whitespace-pre-wrap, [class*="whitespace-pre-wrap"]') || el) : el;
        let content = extractCleanText(body);
        if (content.length < 1) content = extractCleanText(el);
        if (content.length < 1) content = cleanMessageLines(el.innerText || el.textContent || '');
        if (content.length >= 1) out.push({ role, content });
      }
      if (out.length) return { domNodesFound: combined.length, messages: out };
    }

    // Final structural fallback: heading markers or alternating message blocks in main
    const chatBlocks = pruneNestedElements(
      Array.from(rootScope.querySelectorAll('.text-size-chat, .whitespace-pre-wrap, article'))
    ).filter((el) => !el.closest('form, textarea, [contenteditable="true"]'));

    for (const el of chatBlocks) {
      const cls = String(el.className || '');
      const rawPrefix = (el.innerText || el.textContent || '').slice(0, 48).toLowerCase();
      let role = '';
      if (
        el.closest('.items-end, [class*="user-message"], [class*="bg-user-message"]') ||
        rawPrefix.startsWith('you said:')
      ) {
        role = 'user';
      } else if (
        /markdown|prose/.test(cls) ||
        el.querySelector('.markdown, [class*="markdown"]') ||
        rawPrefix.startsWith('chatgpt said:')
      ) {
        role = 'assistant';
      } else {
        role = out.length % 2 === 0 ? 'user' : 'assistant';
      }
      const content = extractCleanText(el) || cleanMessageLines(el.innerText || el.textContent || '');
      if (content.length >= 1) out.push({ role, content });
    }

    return { domNodesFound: chatBlocks.length, messages: out };
  }

  function extractMessagesWithStats() {
    if (PROVIDER === 'chatgpt') {
      return extractChatGPT();
    }

    if (PROVIDER === 'claude') {
      const candidates = pruneNestedElements(
        Array.from(
          document.querySelectorAll(
            '[data-testid="user-message"], .font-claude-message, .font-claude-response, [data-is-streaming="false"], [data-testid*="assistant"]'
          )
        )
      );
      const out = [];
      for (const node of candidates) {
        const testId = (node.getAttribute('data-testid') || '').toLowerCase();
        const role = testId === 'user-message' ? 'user' : 'assistant';
        const body = node.querySelector('.font-markdown, .prose, .whitespace-pre-wrap') || node;
        const content = extractCleanText(body) || cleanMessageLines(node.innerText || node.textContent || '');
        if (content.length >= 1) out.push({ role, content });
      }
      return { domNodesFound: candidates.length, messages: out };
    }

    if (PROVIDER === 'gemini') {
      const turns = pruneNestedElements(querySelectorAllDeep('user-query, model-response'));
      if (turns.length) {
        const out = [];
        for (const node of turns) {
          const tag = node.tagName.toLowerCase();
          const role = tag === 'user-query' ? 'user' : 'assistant';
          const body =
            role === 'user'
              ? (querySelectorDeep('.query-text, [data-test-id="user-query"], .query-content', node) || node)
              : (querySelectorDeep('message-content, .markdown, .model-response-text', node) || node);
          const content = extractCleanText(body) || cleanMessageLines(node.innerText || node.textContent || '');
          if (content.length >= 1) out.push({ role, content });
        }
        return { domNodesFound: turns.length, messages: out };
      }

      const deepFallback = pruneNestedElements(
        querySelectorAllDeep('[data-message-author-role], .user-query-container, .model-response-container, message-content')
      );
      const out = [];
      for (const node of deepFallback) {
        const roleRaw = (node.getAttribute('data-message-author-role') || '').toLowerCase();
        let role = roleRaw === 'user' ? 'user' : (roleRaw === 'assistant' || roleRaw === 'model' ? 'assistant' : '');
        if (!role) {
          const cls = String(node.className || '').toLowerCase();
          role = cls.includes('user-query') ? 'user' : 'assistant';
        }
        const content = extractCleanText(node) || cleanMessageLines(node.innerText || node.textContent || '');
        if (content.length >= 1) out.push({ role, content });
      }
      return { domNodesFound: deepFallback.length, messages: out };
    }

    return { domNodesFound: 0, messages: [] };
  }

  // ── Gemini My Activity (myactivity.google.com/product/gemini) ─────
  function normalizeDateBucket(rawDate) {
    const todayIso = new Date().toISOString().slice(0, 10);
    const s = String(rawDate || '').trim();
    if (!s) return todayIso;
    if (/^\d{8}$/.test(s)) {
      return `${s.slice(0, 4)}-${s.slice(4, 6)}-${s.slice(6, 8)}`;
    }
    if (/^\d{4}-\d{2}-\d{2}/.test(s)) {
      return s.slice(0, 10);
    }
    if (/^today$/i.test(s)) return todayIso;
    if (/^yesterday$/i.test(s)) {
      const y = new Date(Date.now() - 86400000);
      return y.toISOString().slice(0, 10);
    }
    const parsed = new Date(s);
    if (!Number.isNaN(parsed.getTime())) {
      return parsed.toISOString().slice(0, 10);
    }
    return todayIso;
  }

  function isActivityLoginScreen() {
    if (location.hostname.toLowerCase().includes('accounts.google.com')) return true;
    const signInLink = document.querySelector('a[href*="accounts.google.com/ServiceLogin"]');
    const bodyText = (document.body && document.body.innerText) || '';
    if (signInLink && !/Prompted|Gemini Apps/i.test(bodyText)) {
      return true;
    }
    return false;
  }

  function extractGeminiActivity() {
    const cardSelectors = [
      '[data-date] [role="listitem"]',
      '[role="listitem"]',
      '[data-item-id]',
      '.l8sGWb',
      '.xDtQTb'
    ];
    let cards = pruneNestedElements(
      Array.from(document.querySelectorAll(cardSelectors.join(', ')))
    ).filter((el) => {
      const txt = (el.innerText || el.textContent || '').trim();
      return txt.length >= 4 && !/^(Filter by date|Delete activity|Auto-delete)/i.test(txt);
    });

    if (!cards.length) {
      const allBlocks = Array.from(document.querySelectorAll('div, section, article'));
      cards = pruneNestedElements(
        allBlocks.filter((el) => {
          const txt = (el.innerText || '').trim();
          if (txt.length < 10 || txt.length > 6000) return false;
          if (!/^(Prompted|Asked|Created)\b/im.test(txt)) return false;
          return el.querySelectorAll('div').length <= 16;
        })
      );
    }

    const bucketsMap = new Map();
    let totalTurns = 0;

    for (const card of cards) {
      const dateHost = card.closest('[data-date]');
      const rawDate = dateHost ? dateHost.getAttribute('data-date') : '';
      const dateBucket = normalizeDateBucket(rawDate);

      const rawText = extractCleanText(card);
      if (!rawText) continue;

      const lines = rawText
        .split('\n')
        .map((l) => l.trim())
        .filter((l) => {
          if (!l) return false;
          if (/^(Gemini Apps|Gemini|Details|Delete|More options|Activity)$/i.test(l)) return false;
          if (/^\d{1,2}:\d{2}\s*(AM|PM)?\s*(?:•.*)?$/i.test(l)) return false;
          return true;
        });

      if (!lines.length) continue;

      let promptText = '';
      const respLines = [];
      let foundPrompt = false;

      for (const line of lines) {
        if (!foundPrompt && /^(Prompted|Asked|Searched for|Created)\s+/i.test(line)) {
          promptText = line.replace(/^(Prompted|Asked|Searched for|Created)\s+/i, '').trim();
          foundPrompt = true;
        } else if (!foundPrompt) {
          promptText = line;
          foundPrompt = true;
        } else {
          respLines.push(line);
        }
      }

      if (!promptText) continue;

      if (!bucketsMap.has(dateBucket)) {
        bucketsMap.set(dateBucket, []);
      }
      const list = bucketsMap.get(dateBucket);
      list.push({ role: 'user', content: promptText });
      totalTurns += 1;

      const respText = respLines.join('\n').trim();
      if (respText) {
        list.push({ role: 'assistant', content: respText });
        totalTurns += 1;
      }
    }

    const buckets = [];
    for (const [dateBucket, messages] of bucketsMap.entries()) {
      buckets.push({
        provider: 'gemini',
        thread_id: `gemini-app-activity-${dateBucket}`,
        title: `Gemini App Activity (${dateBucket})`,
        url: 'https://myactivity.google.com/product/gemini',
        messages
      });
    }

    return { domNodesFound: cards.length, extractedTurns: totalTurns, buckets };
  }

  function sendIngestToBackground(payload) {
    return new Promise((resolve) => {
      try {
        chrome.runtime.sendMessage({ type: 'INGEST_TURNS', payload }, (res) => {
          if (chrome.runtime.lastError) {
            resolve({ ok: false, error: chrome.runtime.lastError.message });
            return;
          }
          resolve(res || { ok: false, error: 'Empty response from background worker' });
        });
      } catch (e) {
        resolve({ ok: false, error: String(e) });
      }
    });
  }

  async function scrapeActivityOnce() {
    const deadline = Date.now() + 5000;
    let parsed = extractGeminiActivity();

    while (parsed.extractedTurns === 0 && !isActivityLoginScreen() && Date.now() < deadline) {
      await new Promise((r) => setTimeout(r, 400));
      parsed = extractGeminiActivity();
    }

    if (isActivityLoginScreen() && parsed.extractedTurns === 0) {
      return { ok: false, needsLogin: true, extractedTurns: 0, inserted: 0, skipped: 0 };
    }

    if (!parsed.buckets.length) {
      return { ok: true, needsLogin: false, extractedTurns: 0, inserted: 0, skipped: 0 };
    }

    let totalInserted = 0;
    let totalSkipped = 0;
    let lastErr = '';
    let anyAuthErr = false;

    for (const payload of parsed.buckets) {
      const res = await sendIngestToBackground(payload);
      if (res && res.ok) {
        totalInserted += Number(res.inserted || 0);
        totalSkipped += Number(res.skipped || 0);
      } else if (res && res.authError) {
        anyAuthErr = true;
        lastErr = res.error || 'Invalid pairing token (HTTP 401)';
      } else if (res && res.queued) {
        lastErr = 'Jarvis offline — queued for background sync.';
      } else if (res && res.error) {
        lastErr = res.error;
      }
    }

    return {
      ok: !anyAuthErr && !lastErr,
      needsLogin: false,
      extractedTurns: parsed.extractedTurns,
      inserted: totalInserted,
      skipped: totalSkipped,
      error: lastErr || undefined
    };
  }

  function isActivelyStreaming() {
    if (document.querySelector('[data-is-streaming="true"]')) return true;
    if (
      document.querySelector(
        'button[aria-label*="Stop streaming"], button[aria-label*="Stop generating"], button[data-testid="stop-button"]'
      )
    ) {
      return true;
    }
    return false;
  }

  let currentPath = location.pathname;
  let sentHashes = new Set();
  let debounceTimer = null;

  function scheduleCapture(delayMs) {
    if (IS_GEMINI_ACTIVITY) return;
    if (debounceTimer) clearTimeout(debounceTimer);
    debounceTimer = setTimeout(() => {
      debounceTimer = null;
      captureAndSync(false);
    }, delayMs || DEBOUNCE_MS);
  }

  async function captureAndSync(forceNow) {
    if (IS_GEMINI_ACTIVITY) {
      const actRes = await scrapeActivityOnce();
      return {
        ok: Boolean(actRes.ok),
        provider: 'gemini',
        domNodesFound: actRes.extractedTurns,
        extractedTurns: actRes.extractedTurns,
        inserted: actRes.inserted,
        skipped: actRes.skipped,
        needsLogin: Boolean(actRes.needsLogin),
        error: actRes.error
      };
    }

    if (!forceNow && isActivelyStreaming()) {
      scheduleCapture(DEBOUNCE_MS);
      return {
        ok: true,
        deferred: true,
        provider: PROVIDER,
        domNodesFound: 0,
        extractedTurns: 0,
        inserted: 0,
        skipped: 0
      };
    }

    const threadId = extractThreadId();
    const { domNodesFound, messages: allMessages } = extractMessagesWithStats();
    if (!allMessages.length) {
      return {
        ok: true,
        empty: true,
        provider: PROVIDER,
        domNodesFound,
        extractedTurns: 0,
        inserted: 0,
        skipped: 0,
        threadId
      };
    }

    const unsent = [];
    for (const msg of allMessages) {
      const norm = msg.content.replace(/\s+/g, ' ').trim();
      const key = fnv1a(`${threadId}\n${msg.role}\n${norm}`);
      if (forceNow || !sentHashes.has(key)) {
        unsent.push({ role: msg.role, content: msg.content, _hash: key });
      }
    }

    if (!unsent.length) {
      return {
        ok: true,
        alreadySynced: true,
        provider: PROVIDER,
        domNodesFound,
        extractedTurns: allMessages.length,
        inserted: 0,
        skipped: allMessages.length,
        threadId
      };
    }

    const title = extractTitle(allMessages);
    const payload = {
      provider: PROVIDER,
      thread_id: threadId,
      title,
      url: location.href,
      messages: unsent.map((m) => ({ role: m.role, content: m.content }))
    };

    const res = await sendIngestToBackground(payload);
    if (res && (res.ok || res.queued)) {
      unsent.forEach((m) => sentHashes.add(m._hash));
    }

    return {
      ok: Boolean(res && res.ok),
      queued: Boolean(res && res.queued),
      authError: Boolean(res && res.authError),
      status: res && res.status,
      error: res && res.error,
      skippedFlag: Boolean(res && res.skipped),
      provider: PROVIDER,
      domNodesFound,
      extractedTurns: allMessages.length,
      inserted: Number((res && res.inserted) || 0),
      skipped: Number((res && res.skipped) || 0),
      threadId
    };
  }

  function checkRouteChange() {
    if (location.pathname !== currentPath) {
      currentPath = location.pathname;
      sentHashes = new Set();
      scheduleCapture(DEBOUNCE_MS);
    }
  }

  if (!IS_GEMINI_ACTIVITY) {
    const observer = new MutationObserver(() => {
      checkRouteChange();
      scheduleCapture(DEBOUNCE_MS);
    });

    const startObserving = () => {
      if (!document.body) return;
      observer.observe(document.body, {
        childList: true,
        subtree: true,
        characterData: true
      });
      scheduleCapture(DEBOUNCE_MS);
    };

    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', startObserving, { once: true });
    } else {
      startObserving();
    }

    window.addEventListener('popstate', checkRouteChange);
    setInterval(checkRouteChange, ROUTE_POLL_MS);
  }

  chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
    if (!message || !message.type) return false;

    if (message.type === 'MANUAL_SYNC' || message.type === 'SYNC_CURRENT_THREAD') {
      (async () => {
        try {
          const res = await captureAndSync(true);
          sendResponse(res);
        } catch (err) {
          sendResponse({
            ok: false,
            provider: PROVIDER,
            domNodesFound: 0,
            extractedTurns: 0,
            inserted: 0,
            skipped: 0,
            error: String((err && err.message) || err)
          });
        }
      })();
      return true;
    }

    if (message.type === 'SCRAPE_ACTIVITY_ONCE') {
      (async () => {
        try {
          const res = await scrapeActivityOnce();
          sendResponse(res);
        } catch (err) {
          sendResponse({
            ok: false,
            needsLogin: false,
            extractedTurns: 0,
            inserted: 0,
            skipped: 0,
            error: String((err && err.message) || err)
          });
        }
      })();
      return true;
    }

    return false;
  });
})();
