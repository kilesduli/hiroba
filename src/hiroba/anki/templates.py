"""Anki note model templates (including Hiroba English) for one-click creation & export."""

from __future__ import annotations

from typing import Any

HIROBA_ENGLISH_MODEL_NAME = "Hiroba English"

HIROBA_ENGLISH_FIELDS: list[str] = [
    "Word",
    "Phonetic",
    "PartOfSpeech",
    "WordAudio",
    "MainDefinition",
    "Glossary",
    "Sentence",
    "SentenceTranslation",
    "SentenceAudio",
    "Picture",
    "Hint",
    "IsWordAndSentenceCard",
    "IsClickCard",
    "IsSentenceCard",
    "IsAudioCard",
    "MiscInfo",
]

HIROBA_ENGLISH_FRONT_HTML = """<div id="hiroba-en" lang="en">
  <header style="visibility: hidden"></header>
  <main>
    <!-- 1. Default Vocab Card -->
    {{^IsSentenceCard}}{{^IsWordAndSentenceCard}}{{^IsClickCard}}{{^IsAudioCard}}
    <div class="front-vocab">{{Word}}</div>
    {{/IsAudioCard}}{{/IsClickCard}}{{/IsWordAndSentenceCard}}{{/IsSentenceCard}}

    <!-- 2. Sentence Card -->
    {{#IsSentenceCard}}
    <div class="front-sentence">{{Sentence}}</div>
    {{/IsSentenceCard}}

    <!-- 3. Word + Sentence Card -->
    {{#IsWordAndSentenceCard}}
    <div class="front-vocab">{{Word}}</div>
    <div class="front-sub-sentence">{{Sentence}}</div>
    {{/IsWordAndSentenceCard}}

    <!-- 4. Click Card (click word or press C to reveal sentence) -->
    {{#IsClickCard}}
    <div id="click" class="tappable">
      <div class="front-vocab">{{Word}}</div>
    </div>
    <template id="hiroba-click-sentence"><div class="front-sentence">{{Sentence}}</div></template>
    {{/IsClickCard}}

    <!-- 5. Audio Card (clozes <b>target</b> into [...]) -->
    {{#IsAudioCard}}
    <div id="audio">
      <div class="front-sentence">{{Sentence}}</div>
      <div class="front-audio">
        {{#SentenceAudio}}{{SentenceAudio}}{{/SentenceAudio}}
        {{^SentenceAudio}}{{WordAudio}}{{/SentenceAudio}}
      </div>
    </div>
    {{/IsAudioCard}}

    {{#Hint}}
    <div id="hint">{{Hint}}</div>
    {{/Hint}}
  </main>
</div>

<script>
(function() {
  if (window._hirobaClickKeyHandler) {
    document.removeEventListener("keydown", window._hirobaClickKeyHandler);
    window._hirobaClickKeyHandler = null;
  }
  const clickEl = document.getElementById("click");
  const sentenceTpl = document.getElementById("hiroba-click-sentence");
  if (clickEl && sentenceTpl) {
    const orig = clickEl.innerHTML;
    const revealed = sentenceTpl.innerHTML;
    let showingSentence = false;
    const toggle = () => {
      showingSentence = !showingSentence;
      clickEl.innerHTML = showingSentence ? revealed : orig;
    };
    clickEl.addEventListener("click", toggle);
    window._hirobaClickKeyHandler = (e) => {
      if (e.key === "c" || e.key === "C") toggle();
    };
    document.addEventListener("keydown", window._hirobaClickKeyHandler);
  }
  const audioEl = document.getElementById("audio");
  if (audioEl) {
    audioEl.querySelectorAll("b").forEach((node) => {
      node.innerText = "[...]";
    });
  }
})();
</script>"""

HIROBA_ENGLISH_BACK_HTML = """<div id="hiroba-en" lang="en">
  <main>
    <div class="def-header">
      <div class="dh-vocab">
        <div class="vocab">{{Word}}</div>
        <div class="meta-line">
          {{#PartOfSpeech}}<span class="pos-pill">{{PartOfSpeech}}</span>{{/PartOfSpeech}}
          {{#Phonetic}}<span class="phonetic">{{Phonetic}}</span>{{/Phonetic}}
        </div>
        <div class="audio-buttons">{{WordAudio}}{{SentenceAudio}}</div>
      </div>

      {{#Picture}}
      <div class="dh-image">
        <div class="image tappable">{{Picture}}</div>
      </div>
      {{/Picture}}
    </div>

    {{#Sentence}}
    <div class="sentence-card">
      <div class="sentence">{{Sentence}}</div>
      {{#SentenceTranslation}}
      <div class="sentence-tr">{{SentenceTranslation}}</div>
      {{/SentenceTranslation}}
    </div>
    {{/Sentence}}

    <div class="def-info" id="def-info">Primary Definition 1/1</div>
    <div class="main-def">
      <div class="edge tappable" id="edge-prev" onclick="hirobaSwitchDef(-1)"></div>
      <div class="edge tappable" id="edge-next" onclick="hirobaSwitchDef(1)"></div>
      <div class="definition" id="definition-pages">
        {{#MainDefinition}}
        <div id="primary" data-display-name="Primary Definition">{{MainDefinition}}</div>
        {{/MainDefinition}}
        {{#Glossary}}
        <div id="glossaries" data-display-name="Dictionary Glossary">{{Glossary}}</div>
        {{/Glossary}}
      </div>
    </div>

    {{#Hint}}
    <div class="notes-box"><b>Note:</b> {{Hint}}</div>
    {{/Hint}}

    {{#MiscInfo}}
    <details class="misc-details">
      <summary>Source / Misc</summary>
      <div class="misc-info">{{MiscInfo}}</div>
    </details>
    {{/MiscInfo}}
  </main>

  <footer>
    {{#Tags}}
    <div class="tags-container">{{Tags}}</div>
    {{/Tags}}
  </footer>
</div>

<script>
(function() {
  const container = document.getElementById("definition-pages");
  const info = document.getElementById("def-info");
  if (!container) return;
  const pages = Array.from(container.children).filter((el) => el.innerText.trim().length > 0);
  let idx = 0;

  function render() {
    if (pages.length <= 1) {
      if (info) info.style.visibility = "hidden";
      document.querySelectorAll(".edge").forEach((e) => (e.style.display = "none"));
      return;
    }
    pages.forEach((p, i) => {
      p.style.display = (i === idx) ? "block" : "none";
    });
    if (info) {
      const title = pages[idx].dataset.displayName || "Definition";
      info.innerText = `${title} ${idx + 1}/${pages.length}`;
      info.style.visibility = "visible";
    }
  }

  window.hirobaSwitchDef = function(delta) {
    if (pages.length <= 1) return;
    idx = (idx + delta + pages.length) % pages.length;
    render();
  };

  render();
})();
</script>"""

HIROBA_ENGLISH_CSS = """/* Hiroba English — Warm minimalist Anki template inspired by Lapis */
:root {
  --bg-color: #fffaf0;
  --fg-color: #2b2b2b;
  --bg-elevated: #f5efe3;
  --bg-inset: rgba(0, 0, 0, 0.05);
  --fg-subtle: #6e6a63;
  --accent: #3563e9;
  --pos-bg: rgba(53, 99, 233, 0.12);
  --font-sans: "Inter", "SF Pro Display", "Segoe UI", "Noto Sans", "Noto Sans CJK SC", sans-serif;
  --font-serif: "Source Serif 4", "Georgia", "Noto Serif", serif;
}

.nightMode, .night_mode {
  --bg-color: #242424;
  --fg-color: #f3f1eb;
  --bg-elevated: #303030;
  --bg-inset: rgba(255, 255, 255, 0.08);
  --fg-subtle: #a8a49c;
  --accent: #7aa2ff;
  --pos-bg: rgba(122, 162, 255, 0.18);
}

.card {
  background-color: var(--bg-color);
  color: var(--fg-color);
  font-family: var(--font-sans);
  margin: 0;
  padding: 20px 16px;
  text-align: center;
}

#hiroba-en {
  max-width: 760px;
  margin: 0 auto;
}

/* Front */
.front-vocab {
  font-family: var(--font-serif);
  font-size: 46px;
  font-weight: 600;
  letter-spacing: -0.01em;
  margin: 48px auto 12px;
}

.front-sentence {
  font-size: 26px;
  line-height: 1.55;
  margin: 40px auto 14px;
}

.front-sub-sentence, #hint {
  font-size: 18px;
  color: var(--fg-subtle);
  margin-top: 12px;
  line-height: 1.5;
}

.front-sentence b, .front-sub-sentence b, .sentence b {
  color: var(--accent);
  font-weight: 700;
}

.tappable {
  cursor: pointer;
}

/* Back Header */
.def-header {
  display: flex;
  flex-wrap: wrap;
  gap: 14px;
  align-items: center;
  justify-content: center;
  background-color: var(--bg-elevated);
  border-radius: 12px;
  padding: 18px 20px;
}

.dh-vocab {
  flex: 1 1 260px;
  text-align: center;
}

.vocab {
  font-family: var(--font-serif);
  font-size: 40px;
  font-weight: 600;
  line-height: 1.2;
}

.meta-line {
  margin-top: 8px;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  flex-wrap: wrap;
}

.pos-pill {
  font-size: 13px;
  font-weight: 600;
  color: var(--accent);
  background-color: var(--pos-bg);
  padding: 2px 9px;
  border-radius: 999px;
}

.phonetic {
  font-size: 17px;
  color: var(--fg-subtle);
  font-family: "Charis SIL", "Doulos SIL", "DejaVu Sans", var(--font-sans);
}

.audio-buttons {
  margin-top: 10px;
}

.dh-image img {
  max-height: 190px;
  max-width: 280px;
  border-radius: 8px;
  object-fit: cover;
}

/* Sentence block */
.sentence-card {
  margin: 18px auto 12px;
  padding: 12px 16px;
  text-align: left;
  border-radius: 10px;
  background-color: var(--bg-elevated);
}

.sentence {
  font-size: 20px;
  line-height: 1.55;
}

.sentence-tr {
  margin-top: 6px;
  font-size: 15px;
  color: var(--fg-subtle);
  line-height: 1.5;
}

/* Definition container */
.def-info {
  font-size: 13px;
  color: var(--fg-subtle);
  text-align: right;
  margin-top: 10px;
  visibility: hidden;
}

.main-def {
  position: relative;
  background-color: var(--bg-elevated);
  border-left: 5px solid var(--accent);
  border-radius: 0 10px 10px 0;
  padding: 14px 18px;
  margin: 4px auto 12px;
  text-align: left;
  font-size: 17px;
  line-height: 1.7;
  overflow: hidden;
}

.edge {
  position: absolute;
  top: 0;
  width: 36px;
  height: 100%;
  opacity: 0.35;
}

.edge:hover {
  background-color: var(--bg-inset);
}

#edge-prev { left: 0; }
#edge-next { right: 0; }

.notes-box {
  text-align: left;
  font-size: 14px;
  color: var(--fg-subtle);
  margin: 8px auto;
  padding: 8px 12px;
  border-radius: 8px;
  background-color: var(--bg-inset);
}

.misc-details {
  margin-top: 10px;
  text-align: left;
  font-size: 13px;
  color: var(--fg-subtle);
}

.tags-container {
  margin-top: 14px;
  font-size: 12px;
  color: var(--fg-subtle);
}
"""


def build_hiroba_english_create_model_params(
    model_name: str = HIROBA_ENGLISH_MODEL_NAME,
) -> dict[str, Any]:
    """Return exact AnkiConnect ``createModel`` parameters for the Hiroba English note type."""
    return {
        "modelName": model_name,
        "inOrderFields": list(HIROBA_ENGLISH_FIELDS),
        "css": HIROBA_ENGLISH_CSS,
        "isCloze": False,
        "cardTemplates": [
            {
                "Name": "Mining",
                "Front": HIROBA_ENGLISH_FRONT_HTML,
                "Back": HIROBA_ENGLISH_BACK_HTML,
            }
        ],
    }
