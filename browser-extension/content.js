/* Hiroba Companion — Content Script (Shadow DOM UI)
 * Mode 1: Hover Scan (hold Shift/Alt/Ctrl + hover Japanese text -> Yomitan lookup popup -> 1-click Lapis capture)
 * Mode 2: Text Selection Floating Pill (+ Hiroba 制卡 / 查词)
 * Shortcut: Alt+L to immediately send selected text + surrounding sentence
 */
(function () {
  "use strict";

  // Prevent double injection
  if (globalThis.__lapisMinerContentLoaded) return;
  globalThis.__lapisMinerContentLoaded = true;

  const EXT = typeof browser !== "undefined" ? browser : chrome;
  const Scanner = globalThis.LapisTextScanner;
  if (!Scanner) return;

  const BLOCK_TAGS = new Set([
    "P",
    "DIV",
    "LI",
    "TD",
    "TH",
    "BLOCKQUOTE",
    "H1",
    "H2",
    "H3",
    "H4",
    "H5",
    "H6",
    "ARTICLE",
    "SECTION",
    "DD",
    "DT",
    "PRE",
    "FIGCAPTION",
    "MAIN",
    "BODY",
  ]);

  const IGNORED_ANCESTOR_TAGS = new Set(["RT", "RP", "SCRIPT", "STYLE", "NOSCRIPT", "TEMPLATE"]);

  let settings = { ...Scanner.DEFAULT_SETTINGS };
  let shadowRoot = null;
  let hostEl = null;
  let popupEl = null;
  let pillEl = null;
  let toastEl = null;

  let hoverTimer = null;
  let toastTimer = null;
  let autoCloseTimer = null;
  let mouseupTimer = null;
  let lastMouseX = 0;
  let lastMouseY = 0;
  let lastHoverKey = "";
  let activeLookupSeq = 0;
  let isPopupHovered = false;

  // ---------------------------------------------------------------------------
  // Messaging & Settings
  // ---------------------------------------------------------------------------

  function normalizeRuntimeError(rawError) {
    const msg = String(rawError || "");
    const low = msg.toLowerCase();
    if (
      low.includes("extension context invalidated") ||
      low.includes("extension runtime unavailable") ||
      low.includes("receiving end does not exist") ||
      low.includes("message port closed")
    ) {
      return "未连接（插件已重载，请刷新当前网页后重试）";
    }
    return msg || "未连接到 Hiroba 桌面端，请确认桌面应用已启动。";
  }

  function sendBgMessage(msg) {
    return new Promise((resolve) => {
      if (!EXT || !EXT.runtime || !EXT.runtime.sendMessage) {
        resolve({ ok: false, offline: true, error: normalizeRuntimeError("Extension runtime unavailable") });
        return;
      }
      try {
        EXT.runtime.sendMessage(msg, (response) => {
          if (EXT.runtime && EXT.runtime.lastError) {
            resolve({
              ok: false,
              offline: true,
              error: normalizeRuntimeError(EXT.runtime.lastError.message),
            });
            return;
          }
          resolve(response || { ok: false, offline: true, error: "未连接到 Hiroba 桌面端，请确认桌面应用已启动。" });
        });
      } catch (err) {
        resolve({
          ok: false,
          offline: true,
          error: normalizeRuntimeError(err && err.message ? err.message : err),
        });
      }
    });
  }

  let cachedPageUrl = "";
  let cachedPageState = null;

  function invalidatePageActivationCache() {
    cachedPageUrl = "";
    cachedPageState = null;
  }

  function getPageActivationState() {
    const href = window.location.href;
    if (cachedPageState && cachedPageUrl === href) {
      return cachedPageState;
    }
    cachedPageUrl = href;
    cachedPageState = Scanner.isExtensionActiveForUrl(href, settings);
    return cachedPageState;
  }

  function isPageActive() {
    return getPageActivationState().active;
  }

  let lastBadgeKey = "";

  function syncTabBadge() {
    invalidatePageActivationCache();
    const state = getPageActivationState();
    const key = `${state.active}:${state.reason}`;
    if (key === lastBadgeKey) return;
    lastBadgeKey = key;
    sendBgMessage({
      type: "LAPIS_UPDATE_TAB_BADGE",
      active: state.active,
      reason: state.reason,
    });
  }

  async function initSettings() {
    const res = await sendBgMessage({ type: "LAPIS_GET_SETTINGS" });
    if (res && res.ok && res.data) {
      settings = { ...Scanner.DEFAULT_SETTINGS, ...res.data };
    }
    syncTabBadge();
    if (EXT && EXT.storage && EXT.storage.onChanged) {
      EXT.storage.onChanged.addListener((changes) => {
        for (const [key, change] of Object.entries(changes)) {
          if (key in settings && change && "newValue" in change) {
            settings[key] = change.newValue;
          }
        }
        syncTabBadge();
        if (!isPageActive()) {
          clearTimeout(hoverTimer);
          hidePopup();
          hideSelectionPill();
          return;
        }
        if (!settings.enableSelectionPill) {
          hideSelectionPill();
        }
      });
    }
    window.addEventListener("popstate", syncTabBadge);
    window.addEventListener("hashchange", syncTabBadge);
  }

  // ---------------------------------------------------------------------------
  // Shadow DOM UI Setup
  // ---------------------------------------------------------------------------

  const SHADOW_CSS = `
    :host {
      all: initial;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Hiragino Kaku Gothic ProN", "Yu Gothic", "Noto Sans CJK JP", "Noto Sans CJK SC", sans-serif;
      font-size: 13px;
      line-height: 1.5;
      color: #18202c;
    }

    * {
      box-sizing: border-box;
    }

    .lm-card {
      position: fixed;
      z-index: 2147483647;
      pointer-events: auto;
      width: 356px;
      max-width: calc(100vw - 20px);
      background: #ffffff;
      color: #18202c;
      border: 1px solid rgba(30, 64, 175, 0.18);
      border-radius: 12px;
      box-shadow: 0 12px 32px rgba(15, 23, 42, 0.18), 0 2px 6px rgba(15, 23, 42, 0.08);
      overflow: hidden;
      display: none;
      flex-direction: column;
      animation: lm-fade-in 120ms ease-out;
    }

    .lm-card.lm-visible {
      display: flex;
    }

    @keyframes lm-fade-in {
      from { opacity: 0; transform: translateY(3px); }
      to { opacity: 1; transform: translateY(0); }
    }

    .lm-header {
      display: flex;
      align-items: flex-start;
      justify-content: space-between;
      gap: 8px;
      padding: 10px 12px 8px;
      background: linear-gradient(135deg, #eff6ff 0%, #f8fafc 100%);
      border-bottom: 1px solid #e2e8f0;
    }

    .lm-head-main {
      min-width: 0;
      flex: 1;
    }

    .lm-expr-row {
      display: flex;
      align-items: baseline;
      flex-wrap: wrap;
      gap: 6px;
    }

    .lm-expr {
      font-size: 19px;
      font-weight: 700;
      color: #0f172a;
      word-break: break-all;
    }

    .lm-reading {
      font-size: 13px;
      font-weight: 500;
      color: #2563eb;
    }

    .lm-deinflect {
      font-size: 11px;
      color: #64748b;
      background: #e2e8f0;
      padding: 1px 6px;
      border-radius: 999px;
    }

    .lm-close {
      appearance: none;
      border: none;
      background: transparent;
      color: #64748b;
      font-size: 17px;
      line-height: 1;
      cursor: pointer;
      padding: 2px 6px;
      border-radius: 6px;
      flex-shrink: 0;
    }

    .lm-close:hover {
      background: rgba(15, 23, 42, 0.08);
      color: #0f172a;
    }

    .lm-body {
      padding: 8px 12px;
      max-height: 240px;
      overflow-y: auto;
      display: flex;
      flex-direction: column;
      gap: 8px;
    }

    .lm-pills {
      display: flex;
      flex-wrap: wrap;
      gap: 5px;
    }

    .lm-pill-tag {
      display: inline-flex;
      align-items: center;
      font-size: 11px;
      font-weight: 600;
      padding: 2px 7px;
      border-radius: 999px;
      white-space: nowrap;
    }

    .lm-pill-pitch {
      background: #dbeafe;
      color: #1d4ed8;
    }

    .lm-pill-freq {
      background: #dcfce7;
      color: #15803d;
    }

    .lm-compound-box {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 5px;
      padding: 6px 8px;
      background: #f8fafc;
      border: 1px solid #e2e8f0;
      border-radius: 8px;
    }

    .lm-comp-chip {
      display: inline-flex;
      align-items: baseline;
      gap: 4px;
      padding: 2px 7px;
      background: #ffffff;
      border: 1px solid #cbd5e1;
      border-radius: 6px;
      font-size: 12px;
    }

    .lm-comp-text {
      font-weight: 700;
      color: #0f172a;
    }

    .lm-comp-read {
      font-size: 11px;
      color: #2563eb;
    }

    .lm-comp-plus {
      font-size: 11px;
      color: #94a3b8;
      font-weight: 700;
    }

    .lm-entries {
      display: flex;
      flex-direction: column;
      gap: 7px;
    }

    .lm-entry {
      padding-bottom: 6px;
      border-bottom: 1px dashed #e2e8f0;
    }

    .lm-entry:last-child {
      padding-bottom: 0;
      border-bottom: none;
    }

    .lm-entry-meta {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 4px;
      margin-bottom: 2px;
    }

    .lm-dict-badge {
      font-size: 10px;
      font-weight: 600;
      padding: 1px 6px;
      border-radius: 4px;
      background: #1e40af;
      color: #ffffff;
    }

    .lm-pos-badge {
      font-size: 10px;
      padding: 1px 5px;
      border-radius: 4px;
      background: #f1f5f9;
      color: #475569;
    }

    .lm-gloss-list {
      margin: 2px 0 0 16px;
      padding: 0;
      font-size: 12.5px;
      color: #1e293b;
    }

    .lm-gloss-list li {
      margin-bottom: 2px;
    }

    .lm-status-msg {
      font-size: 12.5px;
      color: #475569;
      padding: 6px 8px;
      border-radius: 8px;
      background: #f8fafc;
    }

    .lm-status-error {
      background: #fef2f2;
      color: #b91c1c;
      border: 1px solid #fecaca;
    }

    .lm-sentence-box {
      font-size: 11.5px;
      color: #475569;
      background: #f8fafc;
      border-top: 1px solid #e2e8f0;
      padding: 6px 12px;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }

    .lm-footer {
      display: flex;
      align-items: center;
      gap: 8px;
      padding: 8px 12px 10px;
      background: #f8fafc;
      border-top: 1px solid #e2e8f0;
    }

    .lm-btn {
      appearance: none;
      border: none;
      border-radius: 7px;
      font-size: 12.5px;
      font-weight: 600;
      padding: 7px 11px;
      cursor: pointer;
      transition: background 120ms ease, transform 80ms ease;
      font-family: inherit;
    }

    .lm-btn:active {
      transform: scale(0.98);
    }

    .lm-btn:disabled {
      opacity: 0.6;
      cursor: default;
    }

    .lm-btn-primary {
      flex: 1;
      background: #2563eb;
      color: #ffffff;
    }

    .lm-btn-primary:hover:not(:disabled) {
      background: #1d4ed8;
    }

    .lm-btn-secondary {
      background: #e2e8f0;
      color: #1e293b;
    }

    .lm-btn-secondary:hover:not(:disabled) {
      background: #cbd5e1;
    }

    .lm-btn-success {
      background: #16a34a !important;
      color: #ffffff !important;
    }

    /* Mode 2: Text Selection Floating Pill */
    .lm-selection-pill {
      position: fixed;
      z-index: 2147483647;
      pointer-events: auto;
      display: none;
      align-items: center;
      gap: 2px;
      padding: 3px;
      background: #0f172a;
      color: #ffffff;
      border: 1px solid rgba(148, 163, 184, 0.35);
      border-radius: 999px;
      box-shadow: 0 8px 20px rgba(15, 23, 42, 0.28);
      animation: lm-fade-in 100ms ease-out;
    }

    .lm-selection-pill.lm-visible {
      display: inline-flex;
    }

    .lm-pill-btn {
      appearance: none;
      border: none;
      background: transparent;
      color: #f8fafc;
      font-size: 12px;
      font-weight: 600;
      padding: 4px 10px;
      border-radius: 999px;
      cursor: pointer;
      white-space: nowrap;
      font-family: inherit;
    }

    .lm-pill-btn-primary {
      background: #2563eb;
      color: #ffffff;
    }

    .lm-pill-btn-primary:hover {
      background: #3b82f6;
    }

    .lm-pill-btn-lookup:hover {
      background: rgba(255, 255, 255, 0.14);
    }

    /* Toast */
    .lm-toast {
      position: fixed;
      right: 18px;
      bottom: 18px;
      z-index: 2147483647;
      pointer-events: auto;
      max-width: 340px;
      padding: 9px 14px;
      border-radius: 10px;
      font-size: 12.5px;
      font-weight: 600;
      color: #ffffff;
      background: #1e293b;
      box-shadow: 0 10px 24px rgba(15, 23, 42, 0.25);
      opacity: 0;
      transform: translateY(8px);
      transition: opacity 150ms ease, transform 150ms ease;
      display: none;
    }

    .lm-toast.lm-visible {
      display: block;
      opacity: 1;
      transform: translateY(0);
    }

    .lm-toast.lm-toast-ok {
      background: #15803d;
    }

    .lm-toast.lm-toast-err {
      background: #b91c1c;
    }

    @media (prefers-color-scheme: dark) {
      .lm-card {
        background: #111827;
        color: #f1f5f9;
        border-color: rgba(96, 165, 250, 0.28);
        box-shadow: 0 14px 36px rgba(0, 0, 0, 0.55);
      }
      .lm-header {
        background: linear-gradient(135deg, #172554 0%, #111827 100%);
        border-bottom-color: #1f2937;
      }
      .lm-expr { color: #f8fafc; }
      .lm-reading { color: #60a5fa; }
      .lm-deinflect { background: #1f2937; color: #cbd5e1; }
      .lm-close { color: #94a3b8; }
      .lm-close:hover { background: rgba(255, 255, 255, 0.1); color: #ffffff; }
      .lm-pill-pitch { background: rgba(59, 130, 246, 0.22); color: #93c5fd; }
      .lm-pill-freq { background: rgba(34, 197, 94, 0.2); color: #86efac; }
      .lm-compound-box { background: #1f2937; border-color: #374151; }
      .lm-comp-chip { background: #111827; border-color: #374151; }
      .lm-comp-text { color: #f8fafc; }
      .lm-comp-read { color: #60a5fa; }
      .lm-entry { border-bottom-color: #1f2937; }
      .lm-pos-badge { background: #1f2937; color: #cbd5e1; }
      .lm-gloss-list { color: #e2e8f0; }
      .lm-status-msg { background: #1f2937; color: #cbd5e1; }
      .lm-status-error { background: rgba(185, 28, 28, 0.22); color: #fca5a5; border-color: rgba(248, 113, 113, 0.35); }
      .lm-sentence-box { background: #0f172a; color: #94a3b8; border-top-color: #1f2937; }
      .lm-footer { background: #0f172a; border-top-color: #1f2937; }
      .lm-btn-secondary { background: #1f2937; color: #e2e8f0; }
      .lm-btn-secondary:hover:not(:disabled) { background: #374151; }
    }
  `;

  function ensureShadowUI() {
    if (hostEl && document.documentElement.contains(hostEl) && shadowRoot) {
      return;
    }
    hostEl = document.createElement("div");
    hostEl.id = "hiroba-root";
    shadowRoot = hostEl.attachShadow({ mode: "closed" });

    const style = document.createElement("style");
    style.textContent = SHADOW_CSS;
    shadowRoot.appendChild(style);

    popupEl = document.createElement("div");
    popupEl.className = "lm-card";
    popupEl.addEventListener("mouseenter", () => {
      isPopupHovered = true;
    });
    popupEl.addEventListener("mouseleave", () => {
      isPopupHovered = false;
    });
    shadowRoot.appendChild(popupEl);

    pillEl = document.createElement("div");
    pillEl.className = "lm-selection-pill";
    shadowRoot.appendChild(pillEl);

    toastEl = document.createElement("div");
    toastEl.className = "lm-toast";
    shadowRoot.appendChild(toastEl);

    document.documentElement.appendChild(hostEl);
  }

  function isEventInsideHost(event) {
    if (!hostEl) return false;
    if (event.target === hostEl) return true;
    if (typeof event.composedPath === "function") {
      return event.composedPath().includes(hostEl);
    }
    return false;
  }

  function showToast(message, isOk) {
    ensureShadowUI();
    toastEl.textContent = message;
    toastEl.className = `lm-toast lm-visible ${isOk ? "lm-toast-ok" : "lm-toast-err"}`;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      if (toastEl) {
        toastEl.className = "lm-toast";
      }
    }, 2800);
  }

  function hidePopup() {
    if (autoCloseTimer) {
      clearTimeout(autoCloseTimer);
      autoCloseTimer = null;
    }
    if (popupEl) {
      popupEl.classList.remove("lm-visible");
    }
    isPopupHovered = false;
    lastHoverKey = "";
  }

  function hideSelectionPill() {
    if (pillEl) {
      pillEl.classList.remove("lm-visible");
    }
  }

  function positionElementNearPoint(el, anchorX, anchorY, preferredGap) {
    const gap = typeof preferredGap === "number" ? preferredGap : 14;
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    // Ensure element is rendered so offsetWidth/offsetHeight are measurable
    el.style.left = "0px";
    el.style.top = "0px";
    const rect = el.getBoundingClientRect();
    const w = rect.width || 340;
    const h = rect.height || 180;

    let left = anchorX + 8;
    if (left + w + 10 > vw) {
      left = Math.max(10, vw - w - 10);
    }
    if (left < 10) left = 10;

    let top = anchorY + gap;
    if (top + h + 10 > vh) {
      const above = anchorY - h - gap;
      top = above >= 10 ? above : Math.max(10, vh - h - 10);
    }

    el.style.left = `${Math.round(left)}px`;
    el.style.top = `${Math.round(top)}px`;
  }

  // ---------------------------------------------------------------------------
  // DOM Text & Sentence Extraction
  // ---------------------------------------------------------------------------

  function hasIgnoredAncestor(node) {
    let cur = node && node.nodeType === Node.TEXT_NODE ? node.parentElement : node;
    while (cur && cur !== document.documentElement) {
      if (cur === hostEl) return true;
      if (IGNORED_ANCESTOR_TAGS.has(cur.tagName)) return true;
      cur = cur.parentElement;
    }
    return false;
  }

  function findBlockAncestor(node) {
    let cur = node && node.nodeType === Node.TEXT_NODE ? node.parentElement : node;
    while (cur && cur !== document.body && cur !== document.documentElement) {
      if (BLOCK_TAGS.has(cur.tagName)) {
        return cur;
      }
      cur = cur.parentElement;
    }
    return (node && node.parentElement) || document.body;
  }

  function flattenBlockWithOffsets(blockEl, startNode, startOffset, endNode, endOffset) {
    if (!blockEl || !startNode || !blockEl.contains(startNode)) {
      const raw = startNode && startNode.nodeValue ? startNode.nodeValue : "";
      return { text: raw, start: startOffset || 0, end: endOffset || startOffset || 0 };
    }

    const MAX_WINDOW_SIDE = 320;
    const walker = document.createTreeWalker(blockEl, NodeFilter.SHOW_TEXT, {
      acceptNode(n) {
        if (!n.nodeValue) return NodeFilter.FILTER_REJECT;
        if (hasIgnoredAncestor(n)) return NodeFilter.FILTER_REJECT;
        return NodeFilter.FILTER_ACCEPT;
      },
    });

    // Anchor directly at startNode and expand outward within bounded character limits
    // so huge <article>/<body> containers never get flattened completely.
    walker.currentNode = startNode;
    const startText = startNode.nodeValue || "";
    const clampedStart = Math.max(0, Math.min(startOffset || 0, startText.length));

    const beforeParts = [];
    let beforeLen = 0;
    let prev;
    while (beforeLen < MAX_WINDOW_SIDE && (prev = walker.previousNode())) {
      const val = prev.nodeValue || "";
      if (!val) continue;
      if (beforeLen + val.length > MAX_WINDOW_SIDE) {
        const take = MAX_WINDOW_SIDE - beforeLen;
        beforeParts.push(val.slice(val.length - take));
        beforeLen += take;
        break;
      }
      beforeParts.push(val);
      beforeLen += val.length;
    }
    beforeParts.reverse();
    const prefix = beforeParts.join("");

    walker.currentNode = startNode;
    const parts = [prefix, startText];
    const flatStart = prefix.length + clampedStart;
    let flatEnd =
      endNode === startNode
        ? prefix.length + Math.max(0, Math.min(endOffset != null ? endOffset : clampedStart, startText.length))
        : -1;
    let afterLen = startText.length - clampedStart;

    let next;
    while ((flatEnd === -1 || afterLen < MAX_WINDOW_SIDE) && (next = walker.nextNode())) {
      const val = next.nodeValue || "";
      if (!val) continue;
      const offsetBase = prefix.length + startText.length + (afterLen - (startText.length - clampedStart));
      if (next === endNode) {
        const clampedEnd = Math.max(0, Math.min(endOffset != null ? endOffset : val.length, val.length));
        flatEnd = offsetBase + clampedEnd;
      }
      if (afterLen >= MAX_WINDOW_SIDE && flatEnd !== -1) {
        parts.push(val.slice(0, Math.max(0, endOffset || 0)));
        break;
      }
      parts.push(val);
      afterLen += val.length;
      if (afterLen > MAX_WINDOW_SIDE * 2 && flatEnd === -1) {
        break;
      }
    }

    const text = parts.join("");
    if (flatEnd === -1) {
      flatEnd = flatStart + 1;
    }
    if (flatEnd < flatStart) {
      return { text, start: flatEnd, end: flatStart };
    }
    return { text, start: flatStart, end: flatEnd };
  }

  function isPointNearCharRect(textNode, charIndex, x, y, pad) {
    if (charIndex < 0 || charIndex >= textNode.nodeValue.length) return false;
    try {
      const range = document.createRange();
      range.setStart(textNode, charIndex);
      range.setEnd(textNode, charIndex + 1);
      const rects = range.getClientRects();
      for (const r of rects) {
        if (
          x >= r.left - pad &&
          x <= r.right + pad &&
          y >= r.top - pad &&
          y <= r.bottom + pad
        ) {
          return true;
        }
      }
    } catch (_) {
      return false;
    }
    return false;
  }

  function getTextAtPoint(x, y) {
    let node = null;
    let offset = 0;

    if (typeof document.caretPositionFromPoint === "function") {
      const pos = document.caretPositionFromPoint(x, y);
      if (pos) {
        node = pos.offsetNode;
        offset = pos.offset;
      }
    } else if (typeof document.caretRangeFromPoint === "function") {
      const range = document.caretRangeFromPoint(x, y);
      if (range) {
        node = range.startContainer;
        offset = range.startOffset;
      }
    }

    if (!node || node.nodeType !== Node.TEXT_NODE || !node.nodeValue) {
      return null;
    }
    if (hasIgnoredAncestor(node)) {
      return null;
    }

    const len = node.nodeValue.length;
    if (len === 0) return null;

    // caretPositionFromPoint often snaps to `offset` after a char when hovering its right half.
    const pad = 6;
    let charOffset = offset;
    if (charOffset < len && isPointNearCharRect(node, charOffset, x, y, pad)) {
      // Exact character at charOffset
    } else if (charOffset > 0 && isPointNearCharRect(node, charOffset - 1, x, y, pad)) {
      charOffset = charOffset - 1;
    } else {
      // Pointer is not actually over text (likely empty margin/whitespace)
      return null;
    }

    const block = findBlockAncestor(node);
    const flat = flattenBlockWithOffsets(block, node, charOffset, node, charOffset + 1);
    const snippet = Scanner.extractHoverSnippet(flat.text, flat.start, settings.scanLength);
    if (!snippet) return null;
    const sentence = Scanner.extractSentence(flat.text, flat.start, flat.start + Math.min(snippet.length, 4));
    return { snippet, sentence };
  }

  function getSelectionContext() {
    // Handle <input> / <textarea> selections first
    const active = document.activeElement;
    if (
      active &&
      (active.tagName === "TEXTAREA" ||
        (active.tagName === "INPUT" && /^(text|search|url|tel|email)?$/i.test(active.type)))
    ) {
      const start = active.selectionStart;
      const end = active.selectionEnd;
      if (typeof start === "number" && typeof end === "number" && end > start) {
        const val = active.value || "";
        const selected = val.slice(start, end).trim();
        if (selected) {
          return {
            expression: selected,
            sentence: Scanner.extractSentence(val, start, end) || selected,
            url: window.location.href,
            title: document.title || "",
            rect: active.getBoundingClientRect(),
          };
        }
      }
    }

    const sel = window.getSelection();
    if (!sel || sel.isCollapsed || sel.rangeCount === 0) return null;
    const selectedText = Scanner.stripUnbalancedQuotes(sel.toString().trim());
    if (!selectedText) return null;

    const range = sel.getRangeAt(0);
    if (hasIgnoredAncestor(range.commonAncestorContainer)) return null;

    const block = findBlockAncestor(range.commonAncestorContainer);
    let sentence = selectedText;
    if (range.startContainer.nodeType === Node.TEXT_NODE) {
      const endNode = range.endContainer.nodeType === Node.TEXT_NODE ? range.endContainer : range.startContainer;
      const endOff = range.endContainer.nodeType === Node.TEXT_NODE ? range.endOffset : range.startOffset + selectedText.length;
      const flat = flattenBlockWithOffsets(block, range.startContainer, range.startOffset, endNode, endOff);
      sentence = Scanner.extractSentence(flat.text, flat.start, flat.end) || selectedText;
    } else if (block && block.innerText) {
      const full = block.innerText;
      const idx = full.indexOf(selectedText);
      if (idx !== -1) {
        sentence = Scanner.extractSentence(full, idx, idx + selectedText.length) || selectedText;
      }
    }

    const rect = range.getBoundingClientRect();
    return {
      expression: selectedText,
      sentence,
      url: window.location.href,
      title: document.title || "",
      rect,
    };
  }

  // ---------------------------------------------------------------------------
  // Popup Rendering & Capture Actions
  // ---------------------------------------------------------------------------

  async function sendCaptureToBridge(payload, triggerBtn) {
    if (triggerBtn) {
      triggerBtn.disabled = true;
      triggerBtn.textContent = "发送中…";
    }
    const res = await sendBgMessage({ type: "LAPIS_CAPTURE", payload });
    if (res && res.ok) {
      const preview = payload.expression.length > 20 ? `${payload.expression.slice(0, 20)}…` : payload.expression;
      showToast(`✓ 已发送到 Hiroba: ${preview}`, true);
      if (triggerBtn) {
        triggerBtn.classList.add("lm-btn-success");
        triggerBtn.textContent = "✓ 已发送";
      }
      if (settings.autoCloseAfterCapture) {
        if (autoCloseTimer) clearTimeout(autoCloseTimer);
        autoCloseTimer = setTimeout(() => {
          autoCloseTimer = null;
          hidePopup();
          hideSelectionPill();
        }, 420);
      }
    } else {
      showToast((res && res.error) || "发送到 Hiroba 失败", false);
      if (triggerBtn) {
        triggerBtn.disabled = false;
        triggerBtn.textContent = "重试发送";
      }
    }
  }

  function renderLoadingPopup(queryText, sentence, anchorX, anchorY) {
    ensureShadowUI();
    popupEl.textContent = "";

    const header = document.createElement("div");
    header.className = "lm-header";
    const headMain = document.createElement("div");
    headMain.className = "lm-head-main";
    const expr = document.createElement("div");
    expr.className = "lm-expr";
    expr.textContent = queryText.slice(0, 18);
    headMain.appendChild(expr);
    header.appendChild(headMain);

    const closeBtn = document.createElement("button");
    closeBtn.className = "lm-close";
    closeBtn.textContent = "×";
    closeBtn.title = "关闭 (Esc)";
    closeBtn.addEventListener("click", hidePopup);
    header.appendChild(closeBtn);
    popupEl.appendChild(header);

    const body = document.createElement("div");
    body.className = "lm-body";
    const loading = document.createElement("div");
    loading.className = "lm-status-msg";
    loading.textContent = "正在查询本地词典…";
    body.appendChild(loading);
    popupEl.appendChild(body);

    popupEl.classList.add("lm-visible");
    positionElementNearPoint(popupEl, anchorX, anchorY, 16);
  }

  function renderLookupPopup(lookupResponse, queryText, sentence, anchorX, anchorY) {
    ensureShadowUI();
    popupEl.textContent = "";

    const isOk = Boolean(lookupResponse && lookupResponse.ok);
    const summary = isOk
      ? Scanner.summarizeLookupResult(lookupResponse.data, queryText)
      : Scanner.summarizeLookupResult(null, queryText);

    // Header
    const header = document.createElement("div");
    header.className = "lm-header";

    const headMain = document.createElement("div");
    headMain.className = "lm-head-main";

    const exprRow = document.createElement("div");
    exprRow.className = "lm-expr-row";

    const exprEl = document.createElement("span");
    exprEl.className = "lm-expr";
    exprEl.textContent = summary.expression || queryText;
    exprRow.appendChild(exprEl);

    if (summary.reading && summary.reading !== summary.expression) {
      const readEl = document.createElement("span");
      readEl.className = "lm-reading";
      readEl.textContent = summary.reading;
      exprRow.appendChild(readEl);
    }

    if (summary.deinflectionReasons.length > 0) {
      const deinfEl = document.createElement("span");
      deinfEl.className = "lm-deinflect";
      deinfEl.textContent = summary.deinflectionReasons.slice(0, 2).join(" · ");
      exprRow.appendChild(deinfEl);
    }

    headMain.appendChild(exprRow);
    header.appendChild(headMain);

    const closeBtn = document.createElement("button");
    closeBtn.className = "lm-close";
    closeBtn.textContent = "×";
    closeBtn.title = "关闭 (Esc)";
    closeBtn.addEventListener("click", hidePopup);
    header.appendChild(closeBtn);
    popupEl.appendChild(header);

    // Body
    const body = document.createElement("div");
    body.className = "lm-body";

    if (!isOk) {
      const errBox = document.createElement("div");
      errBox.className = "lm-status-msg lm-status-error";
      errBox.textContent = (lookupResponse && lookupResponse.error) || "无法连接到 Hiroba 桌面端。";
      body.appendChild(errBox);
    } else {
      // Compound breakdown banner (e.g. 中国 + 人)
      if (summary.components.length > 1 || (summary.isCompoundFallback && summary.components.length > 0)) {
        const compBox = document.createElement("div");
        compBox.className = "lm-compound-box";
        summary.components.forEach((comp, idx) => {
          if (idx > 0) {
            const plus = document.createElement("span");
            plus.className = "lm-comp-plus";
            plus.textContent = "+";
            compBox.appendChild(plus);
          }
          const chip = document.createElement("span");
          chip.className = "lm-comp-chip";
          if (comp.summary) chip.title = comp.summary;
          const ct = document.createElement("span");
          ct.className = "lm-comp-text";
          ct.textContent = comp.text || "";
          chip.appendChild(ct);
          if (comp.reading && comp.reading !== comp.text) {
            const cr = document.createElement("span");
            cr.className = "lm-comp-read";
            cr.textContent = comp.reading;
            chip.appendChild(cr);
          }
          compBox.appendChild(chip);
        });
        body.appendChild(compBox);
      }

      // Pitch & Frequency pills
      const hasPills = summary.pitches.length > 0 || summary.frequencies.length > 0;
      if (hasPills) {
        const pills = document.createElement("div");
        pills.className = "lm-pills";

        const seenPitch = new Set();
        for (const p of summary.pitches.slice(0, 4)) {
          const label = Scanner.formatPitchLabel(p.position, p.reading || summary.reading);
          if (!label || seenPitch.has(label)) continue;
          seenPitch.add(label);
          const tag = document.createElement("span");
          tag.className = "lm-pill-tag lm-pill-pitch";
          tag.textContent = label;
          if (p.dictionary) tag.title = p.dictionary;
          pills.appendChild(tag);
        }

        const seenFreq = new Set();
        for (const f of summary.frequencies.slice(0, 4)) {
          const val = f.display_value || (f.value != null ? String(f.value) : "");
          if (!val) continue;
          const label = f.dictionary ? `${f.dictionary}: ${val}` : val;
          if (seenFreq.has(label)) continue;
          seenFreq.add(label);
          const tag = document.createElement("span");
          tag.className = "lm-pill-tag lm-pill-freq";
          tag.textContent = label;
          pills.appendChild(tag);
        }

        if (pills.childElementCount > 0) {
          body.appendChild(pills);
        }
      }

      // Definitions
      if (summary.exactEntries.length > 0) {
        const entriesWrap = document.createElement("div");
        entriesWrap.className = "lm-entries";
        for (const entry of summary.exactEntries.slice(0, 4)) {
          const item = document.createElement("div");
          item.className = "lm-entry";

          const meta = document.createElement("div");
          meta.className = "lm-entry-meta";
          if (entry.dictionary) {
            const db = document.createElement("span");
            db.className = "lm-dict-badge";
            db.textContent = entry.dictionary;
            meta.appendChild(db);
          }
          if (entry.pos && typeof entry.pos === "string") {
            const pb = document.createElement("span");
            pb.className = "lm-pos-badge";
            pb.textContent = entry.pos;
            meta.appendChild(pb);
          } else {
            const tags = Array.isArray(entry.definition_tags) ? entry.definition_tags : [];
            for (const t of tags.slice(0, 3)) {
              if (String(t).toUpperCase() === "MDX") continue;
              const tb = document.createElement("span");
              tb.className = "lm-pos-badge";
              tb.textContent = t;
              meta.appendChild(tb);
            }
          }
          item.appendChild(meta);

          const glossList = document.createElement("ol");
          glossList.className = "lm-gloss-list";
          let texts = [];
          if (Array.isArray(entry.clean_lines) && entry.clean_lines.length > 0) {
            texts = entry.clean_lines;
          } else if (typeof entry.summary === "string" && entry.summary.trim()) {
            texts = entry.summary
              .split(/\r?\n/)
              .map((s) => s.trim())
              .filter(Boolean);
          } else {
            const rawTexts = Array.isArray(entry.glossary_text) ? entry.glossary_text : [];
            texts =
              typeof Scanner.filterCleanGlossaryLines === "function"
                ? Scanner.filterCleanGlossaryLines(rawTexts, entry.expression || summary.expression)
                : rawTexts;
          }
          for (const g of texts.slice(0, 4)) {
            const li = document.createElement("li");
            li.textContent = g;
            glossList.appendChild(li);
          }
          if (glossList.childElementCount > 0) {
            item.appendChild(glossList);
          }
          entriesWrap.appendChild(item);
        }
        body.appendChild(entriesWrap);
      } else if (summary.components.length > 0) {
        const entriesWrap = document.createElement("div");
        entriesWrap.className = "lm-entries";
        for (const comp of summary.components) {
          const item = document.createElement("div");
          item.className = "lm-entry";
          const meta = document.createElement("div");
          meta.className = "lm-entry-meta";
          const badge = document.createElement("span");
          badge.className = "lm-dict-badge";
          badge.textContent = comp.reading ? `${comp.text} (${comp.reading})` : comp.text;
          meta.appendChild(badge);
          item.appendChild(meta);
          if (comp.summary) {
            const p = document.createElement("div");
            p.style.fontSize = "12px";
            p.textContent = comp.summary;
            item.appendChild(p);
          }
          entriesWrap.appendChild(item);
        }
        body.appendChild(entriesWrap);
      } else {
        const empty = document.createElement("div");
        empty.className = "lm-status-msg";
        empty.textContent = "词典中未找到精确词条 — 仍可发送到 Hiroba 桌面端用 AI 分析制卡。";
        body.appendChild(empty);
      }
    }

    popupEl.appendChild(body);

    // Sentence preview
    if (sentence) {
      const sentBox = document.createElement("div");
      sentBox.className = "lm-sentence-box";
      sentBox.textContent = `例句: ${sentence}`;
      sentBox.title = sentence;
      popupEl.appendChild(sentBox);
    }

    // Action Footer: 3 quick modes when sentence context exists (词+句 / 点击 / 仅词) + 整句
    const footer = document.createElement("div");
    footer.className = "lm-footer";
    const resolvedExpr = summary.expression || queryText;
    const resolvedSent = (sentence || "").trim();
    const hasContextSentence = Boolean(resolvedSent && resolvedSent !== resolvedExpr);

    const makeFooterBtn = (label, title, cls, payloadOpts) => {
      const btn = document.createElement("button");
      btn.className = `lm-btn ${cls}`;
      btn.textContent = label;
      btn.title = title;
      btn.addEventListener("click", () => {
        const payload = Scanner.buildCapturePayload({
          expression: resolvedExpr,
          sentence: resolvedSent,
          reading: summary.reading || "",
          definition: summary.definition || "",
          url: window.location.href,
          title: document.title || "",
          ...payloadOpts,
        });
        sendCaptureToBridge(payload, btn);
      });
      return btn;
    };

    if (hasContextSentence) {
      footer.appendChild(
        makeFooterBtn("词+句", "以「词+句」卡型发送到 Hiroba（附带原句并自动标粗）", "lm-btn-primary", {
          cardType: "word_and_sentence",
          isSentence: false,
        })
      );
      footer.appendChild(
        makeFooterBtn("点击", "以「点击」卡型发送到 Hiroba（点击词条显示原句）", "lm-btn-secondary", {
          cardType: "click",
          isSentence: false,
        })
      );
      footer.appendChild(
        makeFooterBtn("仅词", "仅发送单词到 Hiroba（词汇卡，不附带例句）", "lm-btn-secondary", {
          cardType: "vocab",
          sentence: "",
          isSentence: false,
        })
      );
    } else {
      footer.appendChild(
        makeFooterBtn("发送到 Hiroba", "以词汇卡发送到 Hiroba", "lm-btn-primary", {
          cardType: "vocab",
          sentence: "",
          isSentence: false,
        })
      );
    }

    footer.appendChild(
      makeFooterBtn("整句", "仅将整句作为句子卡发送到 Hiroba", "lm-btn-secondary", {
        expression: resolvedSent || resolvedExpr,
        sentence: resolvedSent || resolvedExpr,
        reading: "",
        definition: "",
        cardType: "sentence",
        isSentence: true,
      })
    );

    popupEl.appendChild(footer);
    popupEl.classList.add("lm-visible");
    positionElementNearPoint(popupEl, anchorX, anchorY, 16);
  }

  async function runLookupAtPoint(queryText, sentence, anchorX, anchorY, mode = "exact") {
    const seq = ++activeLookupSeq;
    renderLoadingPopup(queryText, sentence, anchorX, anchorY);
    const response = await sendBgMessage({
      type: "LAPIS_LOOKUP",
      text: queryText,
      offset: 0,
      mode,
      sentence: sentence || "",
    });
    if (seq !== activeLookupSeq) return;
    renderLookupPopup(response, queryText, sentence, anchorX, anchorY);
  }

  // ---------------------------------------------------------------------------
  // Mode 1: Hover Scan
  // ---------------------------------------------------------------------------

  function triggerHoverScan(x, y) {
    if (!isPageActive()) return;
    if (isPopupHovered) return;
    const hit = getTextAtPoint(x, y);
    if (!hit || !hit.snippet) return;
    if (!Scanner.containsScannableText(hit.snippet)) return;

    const hoverKey = `${hit.snippet}::${hit.sentence}`;
    if (hoverKey === lastHoverKey && popupEl && popupEl.classList.contains("lm-visible")) {
      return;
    }
    lastHoverKey = hoverKey;
    hideSelectionPill();
    runLookupAtPoint(hit.snippet, hit.sentence, x, y, "prefix");
  }

  document.addEventListener(
    "mousemove",
    (event) => {
      lastMouseX = event.clientX;
      lastMouseY = event.clientY;
      // Cheapest check first: skip all work on normal pointer movement when modifier isn't held
      if (!Scanner.matchesModifier(event, settings.hoverModifier)) return;
      if (isPopupHovered) return;
      if (!isPageActive()) return;
      if (isEventInsideHost(event)) return;

      clearTimeout(hoverTimer);
      const x = event.clientX;
      const y = event.clientY;
      hoverTimer = setTimeout(() => {
        triggerHoverScan(x, y);
      }, 110);
    },
    { passive: true }
  );

  // Trigger immediately when user already hovers over text and presses the modifier key
  document.addEventListener("keydown", (event) => {
    if (event.repeat) return;
    if (event.key === "Escape") {
      hidePopup();
      hideSelectionPill();
      return;
    }

    if (!isPageActive()) return;

    // Shortcut: Alt+L sends selected text immediately
    if (event.altKey && !event.ctrlKey && !event.metaKey && event.key && event.key.toLowerCase() === "l") {
      const ctx = getSelectionContext();
      if (ctx && ctx.expression) {
        event.preventDefault();
        const payload = Scanner.buildCapturePayload({
          expression: ctx.expression,
          sentence: ctx.sentence,
          url: ctx.url,
          title: ctx.title,
          isSentence: false,
        });
        sendCaptureToBridge(payload, null);
      }
      return;
    }

    if (isPopupHovered) return;
    const mod = String(settings.hoverModifier || "shift").toLowerCase();
    const isPressedMod =
      (mod === "shift" && event.key === "Shift") ||
      (mod === "alt" && event.key === "Alt") ||
      ((mod === "ctrl" || mod === "control") && event.key === "Control");
    if (isPressedMod && (lastMouseX > 0 || lastMouseY > 0)) {
      triggerHoverScan(lastMouseX, lastMouseY);
    }
  });

  // ---------------------------------------------------------------------------
  // Mode 2: Text Selection Floating Pill
  // ---------------------------------------------------------------------------

  function showSelectionPill(ctx) {
    ensureShadowUI();
    pillEl.textContent = "";

    const hasContextSentence = Boolean(
      ctx.sentence && ctx.expression && ctx.sentence.trim() !== ctx.expression.trim()
    );

    const makePillSendBtn = (label, title, cls, cardType) => {
      const btn = document.createElement("button");
      btn.className = `lm-pill-btn ${cls}`;
      btn.textContent = label;
      btn.title = title;
      btn.addEventListener("mousedown", (e) => e.preventDefault());
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        const payload = Scanner.buildCapturePayload({
          expression: ctx.expression,
          sentence: cardType === "vocab" ? "" : ctx.sentence,
          url: ctx.url,
          title: ctx.title,
          isSentence: cardType === "sentence",
          cardType,
        });
        sendCaptureToBridge(payload, btn);
      });
      return btn;
    };

    if (hasContextSentence) {
      pillEl.appendChild(
        makePillSendBtn("词+句", "以「词+句」卡型发送到 Hiroba (Alt+L)", "lm-pill-btn-primary", "word_and_sentence")
      );
      pillEl.appendChild(
        makePillSendBtn("点击", "以「点击」卡型发送到 Hiroba", "lm-pill-btn-lookup", "click")
      );
      pillEl.appendChild(
        makePillSendBtn("仅词", "仅发送单词（不附带例句）", "lm-pill-btn-lookup", "vocab")
      );
    } else {
      pillEl.appendChild(
        makePillSendBtn("+ 制卡", "直接发送到 Hiroba (Alt+L)", "lm-pill-btn-primary", "vocab")
      );
    }

    const lookupBtn = document.createElement("button");
    lookupBtn.className = "lm-pill-btn lm-pill-btn-lookup";
    lookupBtn.textContent = "查词";
    lookupBtn.title = "使用本地词典查询选中文本";
    lookupBtn.addEventListener("mousedown", (e) => e.preventDefault());
    lookupBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      const ax = ctx.rect && ctx.rect.width ? ctx.rect.left : lastMouseX;
      const ay = ctx.rect && ctx.rect.height ? ctx.rect.bottom : lastMouseY;
      hideSelectionPill();
      runLookupAtPoint(ctx.expression, ctx.sentence, ax, ay);
    });
    pillEl.appendChild(lookupBtn);

    pillEl.classList.add("lm-visible");
    const hasRect = ctx.rect && (ctx.rect.width > 0 || ctx.rect.height > 0);
    const anchorX = hasRect ? ctx.rect.left : lastMouseX;
    const anchorY = hasRect ? Math.max(40, ctx.rect.top - 40) : Math.max(40, lastMouseY - 40);
    positionElementNearPoint(pillEl, anchorX, anchorY, 0);
  }

  function refreshSelectionPill() {
    if (!isPageActive() || !settings.enableSelectionPill) {
      hideSelectionPill();
      return;
    }
    const ctx = getSelectionContext();
    if (!ctx || !ctx.expression || ctx.expression.length > 500) {
      hideSelectionPill();
      return;
    }
    showSelectionPill(ctx);
  }

  document.addEventListener("mouseup", (event) => {
    if (isEventInsideHost(event)) return;
    lastMouseX = event.clientX;
    lastMouseY = event.clientY;
    if (!isPageActive()) {
      hideSelectionPill();
      return;
    }
    if (mouseupTimer) clearTimeout(mouseupTimer);
    mouseupTimer = setTimeout(() => {
      mouseupTimer = null;
      refreshSelectionPill();
    }, 25);
  });

  document.addEventListener("mousedown", (event) => {
    if (isEventInsideHost(event)) return;
    hidePopup();
    hideSelectionPill();
  });

  // ---------------------------------------------------------------------------
  // Messages from Background (Context Menu & Toast)
  // ---------------------------------------------------------------------------

  if (EXT && EXT.runtime && EXT.runtime.onMessage) {
    EXT.runtime.onMessage.addListener((message, _sender, sendResponse) => {
      if (!message || typeof message.type !== "string") return false;
      if (message.type === "LAPIS_GET_SELECTION_CONTEXT") {
        const ctx = getSelectionContext();
        sendResponse(
          ctx
            ? {
                expression: ctx.expression,
                sentence: ctx.sentence,
                url: ctx.url,
                title: ctx.title,
              }
            : null
        );
        return false;
      }
      if (message.type === "LAPIS_SHOW_TOAST") {
        showToast(message.message || "", Boolean(message.ok));
        sendResponse({ ok: true });
        return false;
      }
      return false;
    });
  }

  initSettings();
})();
