/* Hiroba Companion — Background Service Worker
 * - Registers right-click context menus ("发送到 Hiroba 制卡")
 * - Proxies localhost HTTP bridge calls (/api/health, /api/lookup, /api/capture, /api/quick-add)
 *   so HTTPS pages never hit mixed-content errors.
 */
"use strict";

if (typeof importScripts === "function" && !globalThis.LapisTextScanner) {
  importScripts("text_scanner.js");
}

const Scanner =
  globalThis.LapisTextScanner ||
  (typeof require === "function" ? require("./text_scanner.js") : null);

const EXT =
  typeof browser !== "undefined"
    ? browser
    : typeof chrome !== "undefined"
      ? chrome
      : null;

const DEFAULT_SETTINGS = Scanner
  ? Scanner.DEFAULT_SETTINGS
  : {
      bridgeUrl: "http://127.0.0.1:18765",
      bridgeToken: "",
      enabled: true,
      autoEnableSites: [],
      hoverModifier: "shift",
      enableSelectionPill: true,
      autoCloseAfterCapture: true,
      scanLength: 24,
    };

const normalizeBridgeUrl = Scanner
  ? Scanner.normalizeBridgeUrl
  : (rawUrl) => rawUrl || DEFAULT_SETTINGS.bridgeUrl;

const parseSiteRules = Scanner
  ? Scanner.parseSiteRules
  : (raw) => (Array.isArray(raw) ? raw : []);

const MENU_CAPTURE_SELECTION = "lapis-capture-selection";
const MENU_CAPTURE_SENTENCE = "lapis-capture-sentence";

let _preferLocalStorage = false;
let _cachedSettings = null;
const _lookupControllersByTab = new Map();

if (EXT && EXT.storage && EXT.storage.onChanged) {
  EXT.storage.onChanged.addListener((_changes, areaName) => {
    if (!areaName || areaName === "sync" || areaName === "local") {
      _cachedSettings = null;
    }
  });
}

function getStorageAreaName() {
  if (EXT && EXT.storage) {
    if (_preferLocalStorage && EXT.storage.local) {
      return "local";
    }
    if (EXT.storage.sync) {
      return "sync";
    }
    if (EXT.storage.local) {
      return "local";
    }
  }
  return "";
}

function getStorageArea() {
  if (EXT && EXT.storage) {
    if (_preferLocalStorage && EXT.storage.local) {
      return EXT.storage.local;
    }
    return EXT.storage.sync || EXT.storage.local;
  }
  return null;
}

function loadSettings() {
  if (_cachedSettings) {
    return Promise.resolve({ ..._cachedSettings });
  }
  return new Promise((resolve) => {
    const area = getStorageArea();
    if (!area) {
      resolve({ ...DEFAULT_SETTINGS });
      return;
    }
    try {
      area.get(DEFAULT_SETTINGS, (items) => {
        if (EXT.runtime && EXT.runtime.lastError) {
          if (EXT.storage.local && area !== EXT.storage.local) {
            _preferLocalStorage = true;
            EXT.storage.local.get(DEFAULT_SETTINGS, (localItems) => {
              _cachedSettings = { ...DEFAULT_SETTINGS, ...(localItems || {}) };
              resolve({ ..._cachedSettings });
            });
          } else {
            resolve({ ...DEFAULT_SETTINGS });
          }
          return;
        }
        _cachedSettings = { ...DEFAULT_SETTINGS, ...(items || {}) };
        resolve({ ..._cachedSettings });
      });
    } catch (_) {
      resolve({ ...DEFAULT_SETTINGS });
    }
  });
}

function saveSettings(partial) {
  return new Promise((resolve, reject) => {
    const area = getStorageArea();
    if (!area) {
      resolve({ ...DEFAULT_SETTINGS, ...(partial || {}) });
      return;
    }
    const clean = { ...(partial || {}) };
    if ("bridgeUrl" in clean) {
      clean.bridgeUrl = normalizeBridgeUrl(clean.bridgeUrl);
    }
    if ("bridgeToken" in clean) {
      clean.bridgeToken = typeof clean.bridgeToken === "string" ? clean.bridgeToken.trim() : "";
    }
    if ("enabled" in clean) {
      clean.enabled = Boolean(clean.enabled);
    }
    if ("autoEnableSites" in clean) {
      clean.autoEnableSites = parseSiteRules(clean.autoEnableSites);
    }
    _cachedSettings = null;
    try {
      area.set(clean, () => {
        if (EXT.runtime && EXT.runtime.lastError) {
          if (EXT.storage.local && area !== EXT.storage.local) {
            _preferLocalStorage = true;
            EXT.storage.local.set(clean, () => {
              if (EXT.runtime && EXT.runtime.lastError) {
                reject(new Error(EXT.runtime.lastError.message));
                return;
              }
              loadSettings().then(resolve);
            });
          } else {
            reject(new Error(EXT.runtime.lastError.message));
          }
          return;
        }
        loadSettings().then(resolve);
      });
    } catch (err) {
      reject(err);
    }
  });
}

async function fetchWithTimeout(url, options, timeoutMs) {
  const opts = options || {};
  const callerSignal = opts.signal || null;
  if (callerSignal && callerSignal.aborted) {
    return {
      ok: false,
      status: 0,
      offline: false,
      aborted: true,
      error: "请求已取消",
    };
  }

  const timeoutController = new AbortController();
  let timedOut = false;
  const timer = setTimeout(() => {
    timedOut = true;
    timeoutController.abort();
  }, timeoutMs);

  let signal = timeoutController.signal;
  let onCallerAbort = null;
  if (callerSignal) {
    if (typeof AbortSignal !== "undefined" && typeof AbortSignal.any === "function") {
      signal = AbortSignal.any([callerSignal, timeoutController.signal]);
    } else {
      const combinedController = new AbortController();
      onCallerAbort = () => combinedController.abort();
      const onTimeoutAbort = () => combinedController.abort();
      callerSignal.addEventListener("abort", onCallerAbort, { once: true });
      timeoutController.signal.addEventListener("abort", onTimeoutAbort, { once: true });
      signal = combinedController.signal;
    }
  }

  try {
    const response = await fetch(url, {
      ...opts,
      signal,
    });
    const text = await response.text();
    let data = null;
    try {
      data = text ? JSON.parse(text) : {};
    } catch (_) {
      data = { raw: text };
    }
    if (!response.ok) {
      const errMsg = (data && (data.error || data.message)) || `HTTP ${response.status}`;
      return {
        ok: false,
        status: response.status,
        error: errMsg,
        data,
        offline: false,
      };
    }
    return { ok: true, status: response.status, data };
  } catch (err) {
    const isCallerAbort = Boolean(callerSignal && callerSignal.aborted && !timedOut);
    if (isCallerAbort) {
      return {
        ok: false,
        status: 0,
        offline: false,
        aborted: true,
        error: "请求已取消",
      };
    }
    const isTimeout = timedOut || (err && err.name === "AbortError");
    return {
      ok: false,
      status: 0,
      offline: true,
      aborted: false,
      error: isTimeout
        ? "未连接到 Hiroba 桌面端（连接超时，请确认桌面应用已启动）。"
        : "未连接到 Hiroba 桌面端，请确认桌面应用已启动且监听端口正确。",
    };
  } finally {
    clearTimeout(timer);
    if (callerSignal && onCallerAbort) {
      callerSignal.removeEventListener("abort", onCallerAbort);
    }
  }
}

function buildBridgeHeaders(settings, extraHeaders) {
  const headers = { ...(extraHeaders || {}) };
  if (settings && typeof settings.bridgeToken === "string" && settings.bridgeToken.trim()) {
    headers["X-Hiroba-Token"] = settings.bridgeToken.trim();
  }
  return headers;
}

async function callHealth(overrideUrl) {
  const settings = await loadSettings();
  const baseUrl = normalizeBridgeUrl(overrideUrl || settings.bridgeUrl);
  const res = await fetchWithTimeout(`${baseUrl}/api/health`, { method: "GET" }, 2500);
  if (!res.ok) return { ...res, bridgeUrl: baseUrl };
  return {
    ok: Boolean(res.data && res.data.ok !== false),
    data: res.data,
    bridgeUrl: baseUrl,
  };
}

async function callLookup(text, offset, mode, sentence, tabKey) {
  const settings = await loadSettings();
  const baseUrl = normalizeBridgeUrl(settings.bridgeUrl);
  const payload = {
    text: typeof text === "string" ? text : "",
    offset: typeof offset === "number" && Number.isFinite(offset) ? offset : 0,
    mode: mode === "prefix" ? "prefix" : "exact",
    sentence: typeof sentence === "string" ? sentence : "",
  };

  let controller = null;
  if (tabKey != null) {
    const prev = _lookupControllersByTab.get(tabKey);
    if (prev) {
      try {
        prev.abort();
      } catch (_) {}
    }
    controller = new AbortController();
    _lookupControllersByTab.set(tabKey, controller);
  }

  try {
    const headers = buildBridgeHeaders(settings, { "Content-Type": "application/json" });
    const opts = {
      method: "POST",
      headers,
      body: JSON.stringify(payload),
    };
    if (controller) {
      opts.signal = controller.signal;
    }
    return await fetchWithTimeout(`${baseUrl}/api/lookup`, opts, 4500);
  } finally {
    if (controller && _lookupControllersByTab.get(tabKey) === controller) {
      _lookupControllersByTab.delete(tabKey);
    }
  }
}

async function callCapture(payload, endpoint) {
  const settings = await loadSettings();
  const baseUrl = normalizeBridgeUrl(settings.bridgeUrl);
  const path = endpoint === "quick-add" ? "/api/quick-add" : "/api/capture";
  const body = {
    expression: typeof payload.expression === "string" ? payload.expression : "",
    sentence: typeof payload.sentence === "string" ? payload.sentence : "",
    reading: typeof payload.reading === "string" ? payload.reading : "",
    definition: typeof payload.definition === "string" ? payload.definition : "",
    url: typeof payload.url === "string" ? payload.url : "",
    title: typeof payload.title === "string" ? payload.title : "",
    is_sentence: Boolean(payload.is_sentence),
    card_type: typeof payload.card_type === "string" ? payload.card_type : "",
  };
  return fetchWithTimeout(
    `${baseUrl}${path}`,
    {
      method: "POST",
      headers: buildBridgeHeaders(settings, { "Content-Type": "application/json" }),
      body: JSON.stringify(body),
    },
    6000
  );
}

function registerContextMenus() {
  if (!EXT || !EXT.contextMenus) return;
  try {
    EXT.contextMenus.removeAll(() => {
      // Ignore lastError on clean install
      void (EXT.runtime && EXT.runtime.lastError);
      EXT.contextMenus.create({
        id: MENU_CAPTURE_SELECTION,
        title: "发送到 Hiroba 制卡",
        contexts: ["selection"],
      });
      EXT.contextMenus.create({
        id: MENU_CAPTURE_SENTENCE,
        title: "整句发送到 Hiroba 制卡",
        contexts: ["selection"],
      });
    });
  } catch (_) {
    // Non-fatal in environments without contextMenus
  }
}

function sendTabMessage(tabId, message, frameId) {
  return new Promise((resolve) => {
    if (!EXT || !EXT.tabs || typeof tabId !== "number") {
      resolve(null);
      return;
    }
    const opts = typeof frameId === "number" ? { frameId } : undefined;
    try {
      const cb = (response) => {
        if (EXT.runtime && EXT.runtime.lastError) {
          resolve(null);
          return;
        }
        resolve(response || null);
      };
      if (opts) {
        EXT.tabs.sendMessage(tabId, message, opts, cb);
      } else {
        EXT.tabs.sendMessage(tabId, message, cb);
      }
    } catch (_) {
      resolve(null);
    }
  });
}

if (EXT && EXT.runtime && EXT.runtime.onInstalled) {
  EXT.runtime.onInstalled.addListener(() => {
    registerContextMenus();
  });
}

if (EXT && EXT.runtime && EXT.runtime.onStartup) {
  EXT.runtime.onStartup.addListener(() => {
    registerContextMenus();
  });
}

if (EXT && EXT.contextMenus && EXT.contextMenus.onClicked) {
  EXT.contextMenus.onClicked.addListener(async (info, tab) => {
    if (
      info.menuItemId !== MENU_CAPTURE_SELECTION &&
      info.menuItemId !== MENU_CAPTURE_SENTENCE
    ) {
      return;
    }
    const isSentence = info.menuItemId === MENU_CAPTURE_SENTENCE;
    const selectedText = (info.selectionText || "").trim();

    let ctx = null;
    if (tab && typeof tab.id === "number") {
      ctx = await sendTabMessage(tab.id, { type: "LAPIS_GET_SELECTION_CONTEXT" }, info.frameId);
    }

    const expression = isSentence
      ? ((ctx && ctx.sentence) || selectedText)
      : ((ctx && ctx.expression) || selectedText);
    const sentence = (ctx && ctx.sentence) || selectedText;

    if (!expression) return;

    const result = await callCapture({
      expression,
      sentence,
      reading: "",
      definition: "",
      url: (ctx && ctx.url) || info.pageUrl || (tab && tab.url) || "",
      title: (ctx && ctx.title) || (tab && tab.title) || "",
      is_sentence: isSentence,
    });

    if (tab && typeof tab.id === "number") {
      const preview = expression.length > 22 ? `${expression.slice(0, 22)}…` : expression;
      sendTabMessage(
        tab.id,
        {
          type: "LAPIS_SHOW_TOAST",
          ok: result.ok,
          message: result.ok
            ? `已发送到 Hiroba: ${preview}`
            : (result.error || "发送失败"),
        },
        info.frameId
      );
    }
  });
}

function updateTabBadge(tabId, active, _reason) {
  if (!EXT || !EXT.action || typeof tabId !== "number") return;
  try {
    if (!active) {
      EXT.action.setBadgeText({ tabId, text: "OFF" });
      if (EXT.action.setBadgeBackgroundColor) {
        EXT.action.setBadgeBackgroundColor({ tabId, color: "#64748b" });
      }
    } else {
      EXT.action.setBadgeText({ tabId, text: "" });
    }
  } catch (_) {
    // Non-fatal in browsers without badge API
  }
}

if (EXT && EXT.runtime && EXT.runtime.onMessage) {
  EXT.runtime.onMessage.addListener((message, sender, sendResponse) => {
    if (!message || typeof message.type !== "string") {
      return false;
    }

    (async () => {
      switch (message.type) {
        case "LAPIS_HEALTH":
          return callHealth(message.bridgeUrl);
        case "LAPIS_LOOKUP": {
          const tabKey = sender && sender.tab && typeof sender.tab.id === "number" ? sender.tab.id : null;
          return callLookup(message.text, message.offset, message.mode, message.sentence, tabKey);
        }
        case "LAPIS_CAPTURE":
          return callCapture(message.payload || {}, "capture");
        case "LAPIS_QUICK_ADD":
          return callCapture(message.payload || {}, "quick-add");
        case "LAPIS_GET_SETTINGS": {
          const data = await loadSettings();
          return { ok: true, data, storageArea: getStorageAreaName() };
        }
        case "LAPIS_SAVE_SETTINGS": {
          const data = await saveSettings(message.settings || {});
          return { ok: true, data, storageArea: getStorageAreaName() };
        }
        case "LAPIS_UPDATE_TAB_BADGE": {
          const tabId =
            typeof message.tabId === "number"
              ? message.tabId
              : sender && sender.tab && typeof sender.tab.id === "number"
                ? sender.tab.id
                : null;
          if (tabId !== null) {
            updateTabBadge(tabId, Boolean(message.active), String(message.reason || ""));
          }
          return { ok: true };
        }
        default:
          return { ok: false, error: `Unknown message type: ${message.type}` };
      }
    })()
      .then((res) => sendResponse(res))
      .catch((err) => sendResponse({ ok: false, error: String(err && err.message ? err.message : err) }));

    return true; // Keep message channel open for async response
  });
}

if (typeof module === "object" && module.exports) {
  module.exports = {
    DEFAULT_SETTINGS,
    normalizeBridgeUrl,
    parseSiteRules,
    buildBridgeHeaders,
    fetchWithTimeout,
    callHealth,
    callLookup,
    callCapture,
    loadSettings,
    saveSettings,
    getStorageAreaName,
  };
}
