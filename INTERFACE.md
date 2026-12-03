# Hiroba Module Interfaces & Contracts

All modules import shared dataclasses from `hiroba.models` and `AppConfig` from `hiroba.config`.
Current package version (`hiroba.__version__`): **`0.2.0`**.

## 1. `hiroba.yomitan`

Public exports in `hiroba.yomitan`:
- `DictionaryDatabase(db_path: Path | str)`
  - `import_zip(zip_path: Path | str, progress_cb: Callable[[float, str], None] | None = None) -> DictionaryInfo`
  - `add_mdx(mdx_path: Path | str, progress_cb: Callable[[float, str], None] | None = None, *, language: str | None = None) -> DictionaryInfo`
  - `scan_mdx_directory(folder: Path | str, *, recursive: bool = True, progress_cb: Callable[[float, str], None] | None = None) -> tuple[list[DictionaryInfo], list[tuple[str, str]]]`
  - `extract_mdx_resource(uri: str, dictionary_title: str = "") -> tuple[bytes, str] | None`
  - `preload_mdx_readers() -> int`
  - `list_dictionaries() -> list[DictionaryInfo]`
  - `set_enabled(dict_id: int, enabled: bool) -> None`
  - `set_priority(dict_id: int, priority: int) -> None`
  - `set_language(dict_id: int, language: str) -> None`
  - `delete_dictionary(dict_id: int) -> None`
  - `find_terms_by_expressions(expressions: Iterable[str], *, language: str | None = None) -> list[dict[str, Any]]`
  - `find_terms_by_readings(readings_hira: Iterable[str], *, language: str | None = None) -> list[dict[str, Any]]`
  - `find_pitch_accents(expression: str, reading: str = "") -> list[PitchAccentEntry]`
  - `find_frequencies(expression: str, reading: str = "") -> list[FrequencyEntry]`
  - `mutation_version: int` (incremented on dictionary mutations to invalidate lookup caches)
  - `close() -> None`
- `YomitanLookupEngine(db: DictionaryDatabase, tokenizer: MorphTokenizer | None = None, use_morphological: bool = True)`
  - `lookup(text: str, max_results: int = 20, *, sentence: str = "") -> LookupResult`
    - Japanese: supports exact term match, reading match, Japanese deinflection (e.g., `食べました` -> `食べる`), and compound word decomposition (e.g., `中国人` -> `中国[ちゅうごく] + 人[じん]`), attaching pitch accents (`PitchAccentEntry`) and frequencies (`FrequencyEntry`) from `term_meta_bank`.
    - English: supports language-scoped Yomitan & MDX dictionary lookups (e.g., OALDPE / LDOCE5++), English lemmatization, and contextual POS resolution when `sentence` is provided.
  - `lookup_sentence_prefix(sentence: str, offset: int = 0) -> LookupResult`
    - Scans longest-match / deinflected Japanese or English terms starting at `offset` (used by browser hover-scan).
  - `analyze_sentence_tokens(sentence: str) -> list[SentenceToken]`
  - `annotate_sentence_furigana(sentence: str) -> str`
  - `is_sentence(text: str) -> bool`
  - `clear_cache() -> None`
- Furigana, Kana & Formatting helpers (`hiroba.yomitan.furigana`):
  - `build_furigana(expression: str, reading: str) -> str`
    - Aligns kanji/kana into Anki Lapis bracket format, e.g.:
      - `build_furigana("中国人", "ちゅうごくじん")` -> `"中国人[ちゅうごくじん]"`
      - `build_furigana("食べる", "たべる")` -> `"食[た]べる"`
      - `build_furigana("おいしい", "おいしい")` -> `"おいしい"`
  - `furigana_to_reading(furigana: str) -> str`
  - `katakana_to_hiragana(text: str) -> str`
  - `hiragana_to_katakana(text: str) -> str`
  - `is_kana(text: str) -> bool` / `has_kanji(text: str) -> bool`
  - `format_glossary_html(entries: list[TermEntry]) -> str`
    - Produces Lapis-compatible `<div style="text-align: left;" class="yomitan-glossary"><ol>...</ol></div>` HTML.
  - `format_pitch_fields(pitches: list[PitchAccentEntry], reading: str) -> tuple[str, str]`
    - Returns `(pitch_position_html, pitch_categories_str)` for Lapis (`PitchPosition` & `PitchCategories`).
  - `parse_pitch_hint(hint: str, reading: str, *, is_verb_or_adj: bool = False) -> tuple[str, str]`
  - `format_frequency_fields(freqs: list[FrequencyEntry]) -> tuple[str, str]`
    - Returns `(frequency_html, freq_sort_str)` for Lapis (`Frequency` & `FreqSort`).
- Morphological tokenizer & structured content (`hiroba.yomitan.tokenizer`, `hiroba.yomitan.structured_content`):
  - `MorphToken`, `MorphTokenizer`, `detect_tokenizer_status`
  - `render_glossary`, `render_glossary_item`, `render_structured_content_html`, `render_structured_content_text`

## 2. `hiroba.anki`

Public exports in `hiroba.anki`:
- `AnkiConnectError(Exception)`
- `AnkiConnectClient(url: str = "http://127.0.0.1:8765", api_key: str = "", timeout: float = 10.0)`
  - `invoke(action: str, *, request_timeout: float | None = None, **params: Any) -> Any`
  - `version(*, timeout: float | None = None) -> int`
  - `is_connected() -> bool`
  - `deck_names() -> list[str]`
  - `create_deck(deck_name: str) -> int`
  - `model_names() -> list[str]`
  - `model_field_names(model_name: str, *, use_cache: bool = True) -> list[str]`
  - `clear_field_cache() -> None`
  - `ensure_english_model(model_name: str = "Hiroba English") -> bool`
    - Creates the 16-field `Hiroba English` note type via `createModel` if missing (returns `True` when created, `False` if already present).
  - `store_media_file(filename: str, data: bytes) -> str`
  - `store_media_file_from_path(path: Path | str, filename: str | None = None) -> str`
  - `find_duplicates(expression: str, deck_name: str | None = None, model_name: str = "Lapis") -> list[int]`
    - Resolves the model's first field automatically (`Expression` for `Lapis`, `Word` for `Hiroba English`, etc.).
  - `find_notes(query: str) -> list[int]`
  - `notes_info(note_ids: list[int]) -> list[dict[str, Any]]`
  - `update_note_fields(note_id: int, fields: dict[str, str], model_name: str | None = None) -> None`
  - `delete_notes(note_ids: list[int]) -> None`
  - `add_lapis_note(draft: LapisNoteDraft, allow_duplicate: bool = False) -> int`
    - Supports `Lapis` (Japanese), `Hiroba English` (English 16-field), `Basic`, and customized variants.
    - Filters outgoing fields against `model_field_names` **before** uploading media so unsupported media slots never leave orphaned files in Anki.
    - Uploads `expression_audio_path` (into `WordAudio` or `ExpressionAudio`), `sentence_audio_path`, and `picture_path` via `storeMediaFile` if not already populated.
- Additional helpers in `hiroba.anki.client` and `hiroba.anki.templates`:
  - `normalize_pos_tokens(raw_pos: str) -> set[str]`
  - `classify_duplicate_notes(note_ids, notes_info, *, current_pos="", current_reading="") -> dict[str, Any]`
    - Distinguishes conflicting duplicates from non-conflicting same-headword notes with different `PartOfSpeech` (English) or `ExpressionReading` (Japanese).
  - `HIROBA_ENGLISH_MODEL_NAME`, `HIROBA_ENGLISH_FIELDS`, `HIROBA_ENGLISH_FRONT_HTML`, `HIROBA_ENGLISH_BACK_HTML`, `HIROBA_ENGLISH_CSS`, `build_hiroba_english_create_model_params(model_name="Hiroba English")`

## 3. `hiroba.llm`

Public exports in `hiroba.llm`:
- `LLMError(Exception)` (carries optional `status_code: int | None`)
- `LLMClient(config: AppConfig)`
  - `analyze_expression(expression: str, sentence: str = "", reading_hint: str = "", is_sentence: bool = False, language: str = "auto") -> LLMAnalysisResult`
    - Calls OpenAI-compatible `/chat/completions` endpoint with a structured JSON prompt for either Japanese (`ja`) or English (`en`, auto-detected when `language="auto"`).
    - Returns `reading` (kana for JA; IPA transcription for EN), `part_of_speech`, `furigana` (JA), `main_definition` in `config.llm_target_lang`, `glossary_html`, `sentence_translation`, `sentence_furigana` (JA), `pitch_hint` (JA), `language`, and `notes`.
  - `analyze_pitch(expression: str, reading: str = "", sentence: str = "", *, sleep_fn: Any = None) -> tuple[str, bool]`
    - Dedicated Japanese Tokyo-standard pitch accent lookup returning `(pitch_hint, is_verb_or_adj)` with exponential backoff retries (1s..32s). Disables DeepSeek `thinking` mode on official `*.deepseek.com` hosts.
  - `translate_sentence(sentence: str, *, language: str | None = None, target_lang: str | None = None, sleep_fn: Any = None, cancel_event: threading.Event | None = None) -> str`
    - Translates Japanese or English sentences into `target_lang` with exponential backoff retries and optional cancellation via `cancel_event`.
  - `ocr_image(image_path: Path | str) -> str`
    - Uses OpenAI-compatible Vision API (`image_url` data URI, downscaled to max 2048px edge) to extract Japanese or English text (horizontal & vertical).
  - `test_connection() -> tuple[bool, str]`

## 4. `hiroba.ocr`

Public exports in `hiroba.ocr`:
- `ScreenshotError(Exception)`
- `capture_area_screenshot(output_path: Path | None = None) -> Path`
  - Supports GNOME/KDE Wayland via `xdg-desktop-portal` (`org.freedesktop.portal.Screenshot` D-Bus), with fallbacks to `grim`+`slurp`, `spectacle`, `gnome-screenshot`.
- `get_clipboard_image(output_path: Path | None = None) -> Path | None`
  - Reads image from Wayland (`wl-paste --type image/png`) or X11 (`xclip`) clipboard.
- `get_clipboard_text() -> str | None`
- `detect_available_backends(config: AppConfig) -> list[dict[str, Any]]`
  - Returns list of `{id, name, available, detail}` for `vision_llm`, `manga_ocr`, `rapidocr`, `tesseract`.
  - Automatically probes both the main Python environment and the isolated OCR sidecar venv (`<data_dir>/ocr-venv`, created by `hiroba-setup --ocr` / `--manga-ocr` on Python 3.14+).
- `run_ocr(image_path: Path | str, config: AppConfig, backend: str | None = None) -> OCRResult`
  - Runs an explicit backend or cascades through enabled & available backends in user-configured priority order (`DEFAULT_OCR_BACKEND_ORDER`: `manga_ocr`, `rapidocr`, `vision_llm`, `tesseract`).
  - Sidecar backends execute via a persistent JSON-lines subprocess worker with a 120s inference timeout and automatic `atexit` cleanup (`shutdown_sidecar_workers()`).

## 5. `hiroba.audio`

Public exports in `hiroba.audio`:
- `AudioError(Exception)`
- `DEFAULT_AUDIO_SOURCE_ORDER: tuple[str, ...] = ("jpod101", "voicevox", "google_tts")`
- `normalize_audio_order(order: list[str] | tuple[str, ...] | None) -> list[str]`
- `detect_available_audio_sources(config: AppConfig, timeout: float = 1.8) -> dict[str, dict[str, object]]`
- `RecordingSession` (context manager wrapping `pw-record` or `ffmpeg` recording; `stop(timeout=5.0) -> Path`)
- `AudioService(config: AppConfig, timeout: float = 12.0)`
  - `fetch_audio(expression: str, reading: str = "", output_dir: Path | None = None, source: str | None = None, lang: str = "ja") -> Path`
  - `fetch_audio_with_source(expression: str, reading: str = "", output_dir: Path | None = None, source: str | None = None, lang: str = "ja") -> tuple[Path, str]`
    - Japanese (`lang="ja"`): tries configured `source` or cascades through user-ordered enabled sources (`jpod101` -> `voicevox` -> `google_tts`), caching `.mp3`/`.wav` files atomically.
    - English (`lang="en"`): tries Free Dictionary API human pronunciation (`en_dict`, respecting `config.english_accent` `us`/`gb` with public-URL validation) -> Google Translate English TTS (`google_tts`, `tl=en` or `en-GB`). Local MDX/MDD embedded audio is extracted via `DictionaryDatabase.extract_mdx_resource`.
  - `play_audio(path: Path | str) -> None` / `stop_playback() -> None`
    - Non-blocking playback via `mpv --no-video`, `pw-play`, `paplay`, or `ffplay`.
  - `start_recording(output_path: Path | None = None) -> RecordingSession`
    - Microphone recording via `pw-record` or `ffmpeg`.
- Additional helpers in `hiroba.audio.service`:
  - `AudioSourceSpec`, `normalize_english_accent`, `get_audio_sources_for_language`, `get_audio_source_spec`

## 6. `hiroba.bridge`

Public exports in `hiroba.bridge`:
- `BridgeServer(host: str = "127.0.0.1", port: int = 18765, lookup_fn: Callable[[str], LookupResult] | None = None, on_capture: Callable[[CapturePayload], None] | None = None, on_quick_add: Callable[[CapturePayload], dict[str, Any]] | None = None, lookup_prefix_fn: Callable[[str, int], LookupResult] | None = None, on_action: Callable[[str], bool] | None = None, auth_token: str = "")`
  - Background threaded `http.server.ThreadingHTTPServer` (HTTP/1.1, `Connection: close`, 10s socket timeout, 1 MiB max JSON request body).
  - **Origin & CORS policy**:
    - Allows requests with no `Origin` header, browser extension origins (`chrome-extension://`, `moz-extension://`, `safari-web-extension://`), and loopback HTTP(S) origins (`127.0.0.1`, `localhost`, `::1`).
    - Rejects external web page origins with `403 Forbidden`.
    - Reflects allowed `Origin` in `Access-Control-Allow-Origin` (with `Vary: Origin`), supports `OPTIONS` preflight, and allows headers `Content-Type, Authorization, X-Hiroba-Token`.
  - **Optional Token Authentication**:
    - When `auth_token` (from `AppConfig.bridge_token`) is non-empty, `/api/lookup`, `/api/capture`, `/api/quick-add`, and `/api/action` require a matching token in either `X-Hiroba-Token: <token>` or `Authorization: Bearer <token>` (compared via `hmac.compare_digest`), returning `401 Unauthorized` otherwise.
    - When `auth_token` is blank (default), localhost requests work with zero configuration. `GET /api/health` is always unauthenticated.
  - **Endpoints**:
    - `GET /api/health` -> `{"ok": true, "app": "hiroba", "version": "0.2.0"}` (reflects `hiroba.__version__`).
    - `GET /api/lookup?text=...&offset=0&mode=exact|prefix&sentence=...` and `POST /api/lookup` with `{"text": "...", "offset": 0, "mode": "exact" | "prefix", "sentence": "..."}` ->
      - When `mode == "prefix"` or `offset > 0` and `lookup_prefix_fn` is provided, dispatches to `lookup_prefix_fn(text, offset)`; otherwise dispatches to `lookup_fn(text[offset:])`.
      - Returns `LookupResult.to_dict()` enriched by `_enrich_lookup_payload` so browser popups match the desktop app 1:1:
        - Each entry in `exact_entries` gains `summary: str`, `clean_lines: list[str]`, and `pos: str` (contextual English POS when `sentence` is supplied, empty string for JA), deduplicated by `(dictionary, summary)`.
        - Top-level `summary_definition: str` summarizes the top entry or compound breakdown.
    - `POST /api/capture` with:
      ```json
      {
        "expression": "...",
        "sentence": "...",
        "reading": "...",
        "definition": "...",
        "url": "...",
        "title": "...",
        "is_sentence": false,
        "card_type": ""
      }
      ```
      - `card_type` accepts `""`, `"vocab"`, `"word_and_sentence"`, `"click"`, `"sentence"`, or `"audio"`. (`"vocab"` clears `sentence` and sets `is_sentence=false`; `"sentence"` sets `is_sentence=true`.)
      - Invokes `on_capture(CapturePayload)` and returns `{"ok": true}`.
    - `POST /api/quick-add` with the same `CapturePayload` JSON body -> invokes `on_quick_add(CapturePayload)` if configured (otherwise `501 Not Implemented`) and returns a JSON dict with `"ok": true`.
    - `POST /api/action` with `{"action": "<name>"}` -> invokes `on_action(action)` if configured (otherwise `501 Not Implemented`); returns `{"ok": true, "action": "<name>"}` when handled or `400 Bad Request` for unknown actions.
  - Lifecycle & properties: `start() -> None`, `stop() -> None`, `is_running: bool`, `port: int` (resolves ephemeral port `0` once bound).
