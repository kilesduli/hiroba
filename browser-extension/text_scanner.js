/* Lapis Miner Companion — Pure text scanning, sentence extraction & API helpers.
 * Zero-build-step UMD module: works directly in browser content/popup/options scripts
 * AND can be require()'d in Node.js for unit testing.
 */
(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) {
    module.exports = api;
  }
  if (root) {
    root.LapisTextScanner = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  const DEFAULT_BRIDGE_URL = "http://127.0.0.1:18765";

  const DEFAULT_SETTINGS = Object.freeze({
    bridgeUrl: DEFAULT_BRIDGE_URL,
    hoverModifier: "shift", // "shift" | "alt" | "ctrl" | "always" | "off"
    enableSelectionPill: true,
    autoCloseAfterCapture: true,
    scanLength: 24,
  });

  const SENTENCE_TERMINATORS = new Set(["。", "！", "？", "!", "?", "\n", "\r"]);
  const HARD_BREAKS = new Set(["\n", "\r"]);
  const SNIPPET_STOPS = new Set([
    "\n",
    "\r",
    "。",
    "！",
    "？",
    "!",
    "?",
    "、",
    "「",
    "」",
    "『",
    "』",
    "（",
    "）",
    "(",
    ")",
    "【",
    "】",
    "・",
  ]);

  const QUOTE_PAIRS = new Map([
    ["「", "」"],
    ["『", "』"],
    ["（", "）"],
    ["(", ")"],
  ]);
  const CLOSING_QUOTES = new Set(["」", "』", "）", ")"]);

  /**
   * Returns true if a single character is Hiragana, Katakana, Kanji, or Japanese iteration mark.
   */
  function isJapaneseChar(ch) {
    if (!ch || typeof ch !== "string") return false;
    const code = ch.codePointAt(0);
    if (code === undefined) return false;
    return (
      (code >= 0x3040 && code <= 0x309f) || // Hiragana
      (code >= 0x30a0 && code <= 0x30ff) || // Katakana
      (code >= 0xff66 && code <= 0xff9f) || // Half-width Katakana
      (code >= 0x4e00 && code <= 0x9fff) || // CJK Unified Ideographs
      (code >= 0x3400 && code <= 0x4dbf) || // CJK Extension A
      code === 0x3005 || // 々
      code === 0x3006 || // 〆
      code === 0x30fc // ー
    );
  }

  /**
   * Returns true if text contains at least one Japanese character.
   */
  function containsJapanese(text) {
    if (!text || typeof text !== "string") return false;
    for (const ch of text) {
      if (isJapaneseChar(ch)) return true;
    }
    return false;
  }

  /**
   * Normalizes and validates a bridge URL.
   */
  function normalizeBridgeUrl(rawUrl) {
    if (!rawUrl || typeof rawUrl !== "string") return DEFAULT_BRIDGE_URL;
    const trimmed = rawUrl.trim().replace(/\/+$/, "");
    if (!trimmed) return DEFAULT_BRIDGE_URL;
    try {
      const parsed = new URL(trimmed);
      if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
        return DEFAULT_BRIDGE_URL;
      }
      return parsed.origin;
    } catch (_) {
      return DEFAULT_BRIDGE_URL;
    }
  }

  /**
   * Checks whether a MouseEvent / KeyboardEvent satisfies the configured hover modifier.
   */
  function matchesModifier(eventLike, modifierSetting) {
    const mode = String(modifierSetting || "shift").toLowerCase();
    if (mode === "off" || mode === "none" || mode === "disabled") {
      return false;
    }
    if (mode === "always") {
      return true;
    }
    if (!eventLike) return false;
    if (mode === "shift") return Boolean(eventLike.shiftKey);
    if (mode === "alt") return Boolean(eventLike.altKey);
    if (mode === "ctrl" || mode === "control") return Boolean(eventLike.ctrlKey);
    return false;
  }

  /**
   * Extracts a lookup snippet starting at `offset` in `fullText`.
   * Stops at sentence/clause boundaries so prefix lookup stays crisp.
   */
  function extractHoverSnippet(fullText, offset, maxLen) {
    if (!fullText || typeof fullText !== "string") return "";
    const limit = typeof maxLen === "number" && maxLen > 0 ? Math.floor(maxLen) : 24;
    let start = Math.max(0, Math.min(offset, fullText.length));

    // Skip leading horizontal whitespace if pointer landed slightly before text
    while (start < fullText.length && (fullText[start] === " " || fullText[start] === "\t" || fullText[start] === "\u3000")) {
      start += 1;
    }
    if (start >= fullText.length) return "";
    if (SNIPPET_STOPS.has(fullText[start])) return "";

    let end = start;
    const maxEnd = Math.min(fullText.length, start + limit);
    while (end < maxEnd) {
      const ch = fullText[end];
      if (end > start && SNIPPET_STOPS.has(ch)) {
        break;
      }
      end += 1;
    }
    return fullText.slice(start, end).trim();
  }

  /**
   * Extracts the surrounding Japanese sentence for a character range [startOffset, endOffset]
   * within `fullText`.
   */
  function extractSentence(fullText, startOffset, endOffset, maxSentenceLen) {
    if (!fullText || typeof fullText !== "string") return "";
    const len = fullText.length;
    if (len === 0) return "";

    const maxLen = typeof maxSentenceLen === "number" && maxSentenceLen > 0 ? maxSentenceLen : 240;
    const safeStart = Math.max(0, Math.min(startOffset, len));
    const safeEnd = Math.max(safeStart, Math.min(typeof endOffset === "number" ? endOffset : safeStart + 1, len));

    // Scan backwards from safeStart to find the sentence start.
    let left = safeStart;
    let openedQuote = null;
    while (left > 0) {
      const prev = fullText[left - 1];
      if (SENTENCE_TERMINATORS.has(prev)) {
        break;
      }
      if (CLOSING_QUOTES.has(prev)) {
        // Stop right after a previous closing quote so prior quoted sentences don't bleed in.
        break;
      }
      if (QUOTE_PAIRS.has(prev)) {
        // Check if this opening quote encloses our target span (closing quote appears after safeStart).
        const matchingClose = QUOTE_PAIRS.get(prev);
        const closeIdx = fullText.indexOf(matchingClose, safeStart);
        if (closeIdx !== -1) {
          openedQuote = matchingClose;
          break;
        }
      }
      left -= 1;
    }

    // Scan forwards from safeEnd to find the sentence end.
    let right = safeEnd;
    while (right < len) {
      const ch = fullText[right];
      if (HARD_BREAKS.has(ch)) {
        break;
      }
      if (openedQuote && ch === openedQuote) {
        break;
      }
      if (SENTENCE_TERMINATORS.has(ch)) {
        right += 1; // Include punctuation like 。！？
        // Consume repeated punctuation like ！？ or ？！
        while (right < len && SENTENCE_TERMINATORS.has(fullText[right]) && !HARD_BREAKS.has(fullText[right])) {
          right += 1;
        }
        break;
      }
      right += 1;
    }

    let sentence = fullText.slice(left, right);
    // Clean up whitespace & line breaks inside the extracted sentence
    sentence = sentence.replace(/[\t\r\n]+/g, " ").replace(/\s{2,}/g, " ").trim();

    // Strip mismatched leading/trailing brackets if only one side was captured
    if (sentence.length > maxLen) {
      const relStart = Math.max(0, safeStart - left);
      const half = Math.floor(maxLen / 2);
      const sliceStart = Math.max(0, Math.min(relStart - half, sentence.length - maxLen));
      sentence = sentence.slice(sliceStart, sliceStart + maxLen).trim();
    }

    return sentence;
  }

  /**
   * Formats a compact pitch accent label from pitch position + reading.
   */
  function formatPitchLabel(position, reading) {
    if (typeof position !== "number" || !Number.isFinite(position)) return "";
    if (position === 0) return `[0] 平板`;
    if (position === 1) return `[1] 頭高`;
    const moraLen = reading ? Array.from(reading.replace(/[ゃゅょぁぃぅぇぉャュョァィゥェォ]/g, "")).length : 0;
    if (moraLen > 0 && position >= moraLen) {
      return `[${position}] 尾高`;
    }
    return `[${position}] 中高`;
  }

  /**
   * Summarizes a `/api/lookup` response (`LookupResult.to_dict()`) into a clean display model
   * for the hover popup, toolbar popup, and capture payload builder.
   */
  function summarizeLookupResult(result, fallbackQuery) {
    const query = (result && typeof result.query === "string" && result.query) || fallbackQuery || "";
    const exactEntries = Array.isArray(result && result.exact_entries) ? result.exact_entries : [];
    const components = Array.isArray(result && result.components) ? result.components : [];
    const pitches = Array.isArray(result && result.pitches) ? result.pitches : [];
    const frequencies = Array.isArray(result && result.frequencies) ? result.frequencies : [];
    const isCompoundFallback = Boolean(result && result.is_compound_fallback);

    let expression = query;
    let reading = (result && result.suggested_reading) || "";
    let furigana = (result && result.suggested_furigana) || "";
    let definition = "";
    let deinflectionReasons = [];

    if (exactEntries.length > 0 && !isCompoundFallback) {
      const top = exactEntries[0];
      if (top.expression) expression = top.expression;
      if (!reading && top.reading) reading = top.reading;
      if (Array.isArray(top.deinflection_reasons) && top.deinflection_reasons.length > 0) {
        deinflectionReasons = top.deinflection_reasons;
      }
      const glossParts = [];
      for (const entry of exactEntries.slice(0, 3)) {
        if (Array.isArray(entry.glossary_text) && entry.glossary_text.length > 0) {
          glossParts.push(entry.glossary_text.slice(0, 3).join("; "));
        }
      }
      definition = glossParts.join(" | ");
    } else if (components.length > 0) {
      const joinedText = components.map((c) => c.text || "").join("");
      if (joinedText) expression = joinedText;
      if (!reading) {
        reading = components.map((c) => c.reading || c.text || "").join("");
      }
      if (!furigana) {
        furigana = components.map((c) => c.furigana || c.text || "").join(" ");
      }
      definition = components
        .map((c) => {
          const head = c.reading && c.reading !== c.text ? `${c.text}(${c.reading})` : c.text;
          return c.summary ? `${head}: ${c.summary}` : head;
        })
        .filter(Boolean)
        .join(" + ");
    }

    const hasMatches = exactEntries.length > 0 || components.length > 0;

    return {
      query,
      expression,
      reading,
      furigana,
      definition,
      isCompoundFallback,
      hasMatches,
      deinflectionReasons,
      exactEntries,
      components,
      pitches,
      frequencies,
    };
  }

  /**
   * Builds the exact JSON payload expected by `POST /api/capture` (matching `CapturePayload`).
   */
  function buildCapturePayload(params) {
    const p = params || {};
    const isSentence = Boolean(p.isSentence || p.is_sentence);
    const rawExpr = typeof p.expression === "string" ? p.expression.trim() : "";
    const rawSentence = typeof p.sentence === "string" ? p.sentence.trim() : "";

    const expression = isSentence ? (rawSentence || rawExpr) : (rawExpr || rawSentence);
    const sentence = rawSentence || (isSentence ? rawExpr : "");

    return {
      expression,
      sentence,
      reading: isSentence ? "" : (typeof p.reading === "string" ? p.reading.trim() : ""),
      definition: isSentence ? "" : (typeof p.definition === "string" ? p.definition.trim() : ""),
      url: typeof p.url === "string" ? p.url : "",
      title: typeof p.title === "string" ? p.title : "",
      is_sentence: isSentence,
    };
  }

  return {
    DEFAULT_BRIDGE_URL,
    DEFAULT_SETTINGS,
    isJapaneseChar,
    containsJapanese,
    normalizeBridgeUrl,
    matchesModifier,
    extractHoverSnippet,
    extractSentence,
    formatPitchLabel,
    summarizeLookupResult,
    buildCapturePayload,
  };
});
