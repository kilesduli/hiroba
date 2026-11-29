/* Lapis Miner Companion — Toolbar Popup Script */
(function () {
  "use strict";

  const EXT = typeof browser !== "undefined" ? browser : chrome;
  const Scanner = globalThis.LapisTextScanner;

  const statusBadge = document.getElementById("status-badge");
  const statusText = document.getElementById("status-text");
  const bridgeUrlLabel = document.getElementById("bridge-url-label");
  const refreshBtn = document.getElementById("refresh-btn");
  const queryInput = document.getElementById("query-input");
  const lookupBtn = document.getElementById("lookup-btn");
  const quickSendWordBtn = document.getElementById("quick-send-word-btn");
  const quickSendSentenceBtn = document.getElementById("quick-send-sentence-btn");
  const feedbackEl = document.getElementById("feedback");

  const resultSection = document.getElementById("result-section");
  const resExpr = document.getElementById("res-expr");
  const resReading = document.getElementById("res-reading");
  const resComponents = document.getElementById("res-components");
  const resPills = document.getElementById("res-pills");
  const resDefs = document.getElementById("res-defs");
  const resCaptureBtn = document.getElementById("res-capture-btn");

  const modifierButtons = Array.from(document.querySelectorAll("#modifier-group .seg-btn"));
  const selectionPillToggle = document.getElementById("selection-pill-toggle");
  const openOptionsBtn = document.getElementById("open-options-btn");

  let currentSummary = null;

  function sendBg(msg) {
    return new Promise((resolve) => {
      EXT.runtime.sendMessage(msg, (response) => {
        if (EXT.runtime.lastError) {
          resolve({ ok: false, error: EXT.runtime.lastError.message });
          return;
        }
        resolve(response || { ok: false, error: "Empty response" });
      });
    });
  }

  function showFeedback(text, isOk) {
    feedbackEl.textContent = text;
    feedbackEl.className = `feedback ${isOk ? "ok" : "err"}`;
    feedbackEl.hidden = false;
  }

  function clearFeedback() {
    feedbackEl.hidden = true;
  }

  async function refreshHealth() {
    statusBadge.className = "status-badge status-checking";
    statusText.textContent = "检测中…";
    const res = await sendBg({ type: "LAPIS_HEALTH" });
    if (res.bridgeUrl) {
      bridgeUrlLabel.textContent = res.bridgeUrl;
    }
    if (res.ok) {
      const ver = res.data && res.data.version ? ` v${res.data.version}` : "";
      statusBadge.className = "status-badge status-online";
      statusText.textContent = `已连接${ver}`;
    } else {
      statusBadge.className = "status-badge status-offline";
      statusText.textContent = "未连接";
    }
  }

  function highlightModifier(mod) {
    const normalized = String(mod || "shift").toLowerCase();
    for (const btn of modifierButtons) {
      const key = btn.dataset.mod;
      const isMatch = key === normalized || (key === "off" && normalized === "none");
      btn.classList.toggle("active", isMatch);
    }
  }

  async function loadSettings() {
    const res = await sendBg({ type: "LAPIS_GET_SETTINGS" });
    if (res && res.ok && res.data) {
      bridgeUrlLabel.textContent = res.data.bridgeUrl || Scanner.DEFAULT_BRIDGE_URL;
      highlightModifier(res.data.hoverModifier);
      selectionPillToggle.checked = Boolean(res.data.enableSelectionPill);
    }
  }

  function renderResult(summary) {
    currentSummary = summary;
    resExpr.textContent = summary.expression || summary.query;
    resReading.textContent =
      summary.reading && summary.reading !== summary.expression ? summary.reading : "";

    resComponents.textContent = "";
    if (summary.components.length > 1 || (summary.isCompoundFallback && summary.components.length > 0)) {
      summary.components.forEach((c) => {
        const chip = document.createElement("span");
        chip.className = "comp-chip";
        chip.textContent = c.reading ? `${c.text} [${c.reading}]` : c.text;
        resComponents.appendChild(chip);
      });
      resComponents.hidden = false;
    } else {
      resComponents.hidden = true;
    }

    resPills.textContent = "";
    for (const p of summary.pitches.slice(0, 3)) {
      const label = Scanner.formatPitchLabel(p.position, p.reading || summary.reading);
      if (!label) continue;
      const el = document.createElement("span");
      el.className = "pill";
      el.textContent = label;
      resPills.appendChild(el);
    }
    for (const f of summary.frequencies.slice(0, 2)) {
      const val = f.display_value || (f.value != null ? String(f.value) : "");
      if (!val) continue;
      const el = document.createElement("span");
      el.className = "pill";
      el.textContent = f.dictionary ? `${f.dictionary}: ${val}` : val;
      resPills.appendChild(el);
    }
    resPills.hidden = resPills.childElementCount === 0;

    resDefs.textContent = "";
    if (summary.exactEntries.length > 0) {
      for (const e of summary.exactEntries.slice(0, 3)) {
        const row = document.createElement("div");
        row.className = "def-item";
        if (e.dictionary) {
          const badge = document.createElement("span");
          badge.className = "def-dict";
          badge.textContent = e.dictionary;
          row.appendChild(badge);
        }
        const txt = document.createElement("span");
        txt.textContent = Array.isArray(e.glossary_text) ? e.glossary_text.slice(0, 3).join("; ") : "";
        row.appendChild(txt);
        resDefs.appendChild(row);
      }
    } else if (summary.components.length > 0) {
      for (const c of summary.components) {
        const row = document.createElement("div");
        row.className = "def-item";
        row.textContent = `${c.text}${c.reading ? ` (${c.reading})` : ""}: ${c.summary || ""}`;
        resDefs.appendChild(row);
      }
    } else {
      const row = document.createElement("div");
      row.className = "def-item";
      row.textContent = "词典未命中，仍可直接发送到 Lapis 桌面端制卡。";
      resDefs.appendChild(row);
    }

    resultSection.hidden = false;
  }

  async function doLookup() {
    const text = queryInput.value.trim();
    if (!text) return;
    clearFeedback();
    lookupBtn.disabled = true;
    const res = await sendBg({ type: "LAPIS_LOOKUP", text, offset: 0 });
    lookupBtn.disabled = false;
    if (!res.ok) {
      resultSection.hidden = true;
      showFeedback(res.error || "查词失败，请检查桌面应用是否运行。", false);
      return;
    }
    const summary = Scanner.summarizeLookupResult(res.data, text);
    renderResult(summary);
  }

  async function getActiveTabMeta() {
    return new Promise((resolve) => {
      if (!EXT || !EXT.tabs || !EXT.tabs.query) {
        resolve({ url: "", title: "" });
        return;
      }
      EXT.tabs.query({ active: true, currentWindow: true }, (tabs) => {
        const tab = Array.isArray(tabs) && tabs[0];
        resolve({
          url: (tab && tab.url) || "",
          title: (tab && tab.title) || "",
        });
      });
    });
  }

  async function doCapture(params) {
    clearFeedback();
    const tabMeta = await getActiveTabMeta();
    const payload = Scanner.buildCapturePayload({
      ...params,
      url: tabMeta.url,
      title: tabMeta.title,
    });
    if (!payload.expression) {
      showFeedback("请先输入日语词汇或句子。", false);
      return;
    }
    const res = await sendBg({ type: "LAPIS_CAPTURE", payload });
    if (res.ok) {
      showFeedback(`✓ 已发送到 Lapis Miner: ${payload.expression.slice(0, 20)}`, true);
    } else {
      showFeedback(res.error || "发送失败，请确认桌面端已启动。", false);
    }
  }

  refreshBtn.addEventListener("click", refreshHealth);
  lookupBtn.addEventListener("click", doLookup);
  queryInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      doLookup();
    }
  });

  quickSendWordBtn.addEventListener("click", () => {
    const text = queryInput.value.trim();
    doCapture({ expression: text, sentence: text, isSentence: false });
  });

  quickSendSentenceBtn.addEventListener("click", () => {
    const text = queryInput.value.trim();
    doCapture({ expression: text, sentence: text, isSentence: true });
  });

  resCaptureBtn.addEventListener("click", () => {
    if (!currentSummary) return;
    doCapture({
      expression: currentSummary.expression || queryInput.value.trim(),
      sentence: queryInput.value.trim() || currentSummary.expression,
      reading: currentSummary.reading,
      definition: currentSummary.definition,
      isSentence: false,
    });
  });

  modifierButtons.forEach((btn) => {
    btn.addEventListener("click", async () => {
      const mod = btn.dataset.mod;
      highlightModifier(mod);
      await sendBg({ type: "LAPIS_SAVE_SETTINGS", settings: { hoverModifier: mod } });
    });
  });

  selectionPillToggle.addEventListener("change", async () => {
    await sendBg({
      type: "LAPIS_SAVE_SETTINGS",
      settings: { enableSelectionPill: selectionPillToggle.checked },
    });
  });

  openOptionsBtn.addEventListener("click", () => {
    if (EXT.runtime && EXT.runtime.openOptionsPage) {
      EXT.runtime.openOptionsPage();
    }
  });

  loadSettings().then(refreshHealth);
})();
