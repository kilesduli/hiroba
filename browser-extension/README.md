# Lapis Miner Companion (Browser Extension)

Zero-build-step Manifest V3 browser extension for **Lapis Miner** — enabling Japanese hover-scan lookup, text-selection capture (for compound words & full sentences), right-click context menu mining, and `Alt+L` quick capture directly into the Lapis Miner desktop GTK app.

## Installation (Zero Build Step)

### Chrome / Edge / Brave / Chromium
1. Open `chrome://extensions` (or `edge://extensions`).
2. Enable **Developer mode** (top-right toggle).
3. Click **Load unpacked** and select this `browser-extension/` directory.
4. Pin **Lapis Miner Companion** to your toolbar to check live connection status.

### Firefox (121+)
1. Open `about:debugging#/runtime/this-firefox`.
2. Click **Load Temporary Add-on…**.
3. Select `browser-extension/manifest.json`.

> **Tip:** To test on local HTML files like `test_page.html` in Chrome/Edge, open the extension's **Details** page and enable **"Allow access to file URLs"**.

## Usage

Make sure the **Lapis Miner** desktop app is running (default local bridge: `http://127.0.0.1:18765`).

1. **Mode 1 — Hover Scan (鼠标悬停取词)**
   - Hold `Shift` (configurable: `Shift` / `Alt` / `Ctrl` / `Always` / `Off`) and move the mouse over Japanese text.
   - View Yomitan definitions, compound breakdown (`中国 + 人`), pitch accent, and frequency pills.
   - Click **发送到 Lapis 制卡** (word + surrounding sentence) or **整句制卡** (`is_sentence: true`).
2. **Mode 2 — Text Selection Pill (划词取词)**
   - Drag-select any compound word (e.g. `中国人`) or full sentence.
   - Click **`+ Lapis 制卡`** to send immediately, or **`查词`** to inspect dictionary results first.
3. **Keyboard Shortcut & Right-Click Menu**
   - Select text and press **`Alt+L`** to send immediately.
   - Right-click any selection → **发送到 Lapis Miner 制卡** or **整句发送到 Lapis Miner 制卡**.

## Quick Test Page

Open [`test_page.html`](./test_page.html) in your browser after loading the extension to test hover-scan, `<ruby>` furigana skipping, compound words (`中国人`), conjugated verbs, and quoted dialogue.
