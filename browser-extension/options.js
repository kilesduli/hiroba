/* Hiroba Companion — Options Page Script */
(function () {
  "use strict";

  const EXT = typeof browser !== "undefined" ? browser : chrome;
  const Scanner = globalThis.LapisTextScanner;

  const form = document.getElementById("options-form");
  const bridgeUrlInput = document.getElementById("bridge-url");
  const bridgeTokenInput = document.getElementById("bridge-token");
  const extensionEnabledCheck = document.getElementById("extension-enabled");
  const autoEnableSitesTextarea = document.getElementById("auto-enable-sites");
  const hoverModifierSelect = document.getElementById("hover-modifier");
  const scanLengthInput = document.getElementById("scan-length");
  const selectionPillCheck = document.getElementById("enable-selection-pill");
  const autoCloseCheck = document.getElementById("auto-close-capture");
  const testBtn = document.getElementById("test-btn");
  const resetBtn = document.getElementById("reset-btn");
  const testStatus = document.getElementById("test-status");
  const saveStatus = document.getElementById("save-status");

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

  function showBanner(el, text, isOk) {
    el.textContent = text;
    el.className = `banner ${isOk ? "ok" : "err"}`;
    el.hidden = false;
  }

  function applyToForm(data) {
    const s = { ...Scanner.DEFAULT_SETTINGS, ...(data || {}) };
    bridgeUrlInput.value = s.bridgeUrl;
    bridgeTokenInput.value = typeof s.bridgeToken === "string" ? s.bridgeToken : "";
    extensionEnabledCheck.checked = s.enabled !== false;
    autoEnableSitesTextarea.value = Scanner.parseSiteRules(s.autoEnableSites).join("\n");
    const mod = s.hoverModifier === "none" ? "off" : s.hoverModifier;
    hoverModifierSelect.value = mod;
    scanLengthInput.value = String(s.scanLength || 24);
    selectionPillCheck.checked = Boolean(s.enableSelectionPill);
    autoCloseCheck.checked = Boolean(s.autoCloseAfterCapture);
  }

  async function loadCurrent() {
    const res = await sendBg({ type: "LAPIS_GET_SETTINGS" });
    if (res && res.ok) {
      applyToForm(res.data);
    } else {
      applyToForm(Scanner.DEFAULT_SETTINGS);
    }
  }

  testBtn.addEventListener("click", async () => {
    const url = Scanner.normalizeBridgeUrl(bridgeUrlInput.value);
    bridgeUrlInput.value = url;
    testBtn.disabled = true;
    showBanner(testStatus, `正在测试连接 ${url}/api/health …`, true);
    const res = await sendBg({ type: "LAPIS_HEALTH", bridgeUrl: url });
    testBtn.disabled = false;
    if (res && res.ok) {
      const app = (res.data && res.data.app) || "hiroba";
      const ver = (res.data && res.data.version) || "";
      showBanner(testStatus, `✓ 连接成功！已连接到 ${app} ${ver} (${url})`, true);
    } else {
      showBanner(testStatus, `✗ 连接失败：${(res && res.error) || "请确认桌面应用已运行"}`, false);
    }
  });

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const scanLen = Math.max(6, Math.min(64, Number.parseInt(scanLengthInput.value, 10) || 24));
    const newSettings = {
      bridgeUrl: Scanner.normalizeBridgeUrl(bridgeUrlInput.value),
      bridgeToken: bridgeTokenInput.value.trim(),
      enabled: extensionEnabledCheck.checked,
      autoEnableSites: Scanner.parseSiteRules(autoEnableSitesTextarea.value),
      hoverModifier: hoverModifierSelect.value,
      scanLength: scanLen,
      enableSelectionPill: selectionPillCheck.checked,
      autoCloseAfterCapture: autoCloseCheck.checked,
    };
    const res = await sendBg({ type: "LAPIS_SAVE_SETTINGS", settings: newSettings });
    if (res && res.ok) {
      applyToForm(res.data);
      showBanner(saveStatus, "✓ 设置已保存，并已同步到所有打开的标签页。", true);
    } else {
      showBanner(saveStatus, `保存失败：${(res && res.error) || "未知错误"}`, false);
    }
  });

  resetBtn.addEventListener("click", async () => {
    const res = await sendBg({
      type: "LAPIS_SAVE_SETTINGS",
      settings: { ...Scanner.DEFAULT_SETTINGS },
    });
    applyToForm((res && res.data) || Scanner.DEFAULT_SETTINGS);
    showBanner(saveStatus, "✓ 已恢复为默认设置。", true);
  });

  loadCurrent();
})();
