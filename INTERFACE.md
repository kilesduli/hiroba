# Lapis Miner Module Interfaces & Contracts

All modules import shared dataclasses from `lapis_miner.models` and `AppConfig` from `lapis_miner.config`.

## 1. `lapis_miner.yomitan` (Owner: `yomitan-core`)

Public exports in `lapis_miner.yomitan`:
- `DictionaryDatabase(db_path: Path)`
  - `import_zip(zip_path: Path | str, progress_cb: Callable[[float, str], None] | None = None) -> DictionaryInfo`
  - `list_dictionaries() -> list[DictionaryInfo]`
  - `set_enabled(dict_id: int, enabled: bool) -> None`
  - `set_priority(dict_id: int, priority: int) -> None`
  - `delete_dictionary(dict_id: int) -> None`
  - `close() -> None`
- `YomitanLookupEngine(db: DictionaryDatabase)`
  - `lookup(text: str, max_results: int = 20) -> LookupResult`
    - Supports exact term match, reading match, Japanese deinflection (e.g., 食べました -> 食べる), AND compound word decomposition (e.g., 中国人 -> 中国[ちゅうごく] + 人[じん] -> suggested_reading='ちゅうごくじん', suggested_furigana='中国[ちゅうごく] 人[じん]' or '中国人[ちゅうごくじん]').
    - Attaches pitch accents (`PitchAccentEntry`) and frequencies (`FrequencyEntry`) from `term_meta_bank`.
  - `lookup_sentence_prefix(sentence: str, offset: int = 0) -> LookupResult`
    - Useful for browser hover-scan at a character offset in a sentence!
- Furigana & Kana helpers (`lapis_miner.yomitan.furigana`):
  - `build_furigana(expression: str, reading: str) -> str`
    - Aligns kanji/kana into Anki Lapis bracket format, e.g.:
      - `build_furigana("中国人", "ちゅうごくじん")` -> `"中国人[ちゅうごくじん]"`
      - `build_furigana("食べる", "たべる")` -> `"食[た]べる"`
      - `build_furigana("おいしい", "おいしい")` -> `"おいしい"`
  - `furigana_to_reading(furigana: str) -> str`
  - `katakana_to_hiragana(text: str) -> str`
  - `hiragana_to_katakana(text: str) -> str`
  - `format_glossary_html(entries: list[TermEntry]) -> str`
    - Produces Lapis-compatible `<div style="text-align: left;" class="yomitan-glossary"><ol>...</ol></div>` HTML.
  - `format_pitch_fields(pitches: list[PitchAccentEntry], reading: str) -> tuple[str, str]`
    - Returns `(pitch_position_html, pitch_categories_str)` for Lapis (`PitchPosition` & `PitchCategories`).
  - `format_frequency_fields(freqs: list[FrequencyEntry]) -> tuple[str, str]`
    - Returns `(frequency_html, freq_sort_str)` for Lapis (`Frequency` & `FreqSort`).

## 2. `lapis_miner.anki` (Owner: `services-core`)

Public exports in `lapis_miner.anki`:
- `AnkiConnectError(Exception)`
- `AnkiConnectClient(url: str = "http://127.0.0.1:8765", api_key: str = "", timeout: float = 10.0)`
  - `version() -> int`
  - `is_connected() -> bool`
  - `deck_names() -> list[str]`
  - `model_names() -> list[str]`
  - `model_field_names(model_name: str) -> list[str]`
  - `store_media_file(filename: str, data: bytes) -> str`
  - `store_media_file_from_path(path: Path | str, filename: str | None = None) -> str`
  - `find_duplicates(expression: str, deck_name: str | None = None, model_name: str = "Lapis") -> list[int]`
  - `add_lapis_note(draft: LapisNoteDraft, allow_duplicate: bool = False) -> int`
    - Automatically uploads `expression_audio_path`, `sentence_audio_path`, `picture_path` via `storeMediaFile` and sets `[sound:...]` / `<img src="...">` in the fields if not already set.
    - Filters fields against `model_field_names` if available so custom/older Lapis variants never error.

## 3. `lapis_miner.llm` (Owner: `services-core`)

Public exports in `lapis_miner.llm`:
- `LLMError(Exception)`
- `LLMClient(config: AppConfig)`
  - `analyze_expression(expression: str, sentence: str = "", reading_hint: str = "", is_sentence: bool = False) -> LLMAnalysisResult`
    - Calls OpenAI-compatible `/chat/completions` endpoint with structured JSON prompt.
    - Returns reading (kana), furigana (`漢字[かんじ]`), concise `main_definition` in target language, detailed `glossary_html`, `sentence_translation`, `sentence_furigana`, `pitch_hint`, `notes`.
  - `ocr_image(image_path: Path | str) -> str`
    - Uses OpenAI-compatible Vision API (`image_url` data URI) to extract Japanese text cleanly (both horizontal & vertical).
  - `test_connection() -> tuple[bool, str]`

## 4. `lapis_miner.ocr` (Owner: `services-core`)

Public exports in `lapis_miner.ocr`:
- `ScreenshotError(Exception)`
- `capture_area_screenshot(output_path: Path | None = None) -> Path`
  - Supports GNOME/KDE Wayland via `xdg-desktop-portal` (`org.freedesktop.portal.Screenshot` D-Bus), with fallbacks to `grim`+`slurp`, `spectacle`, `gnome-screenshot`.
- `get_clipboard_image(output_path: Path | None = None) -> Path | None`
  - Reads image from Wayland (`wl-paste --type image/png`) or X11 (`xclip`) clipboard.
- `detect_available_backends(config: AppConfig) -> list[dict[str, Any]]`
  - Returns list of `{id, name, available, detail}` for `vision_llm`, `manga_ocr`, `rapidocr`, `tesseract`.
- `run_ocr(image_path: Path | str, config: AppConfig, backend: str | None = None) -> OCRResult`

## 5. `lapis_miner.audio` (Owner: `services-core`)

Public exports in `lapis_miner.audio`:
- `AudioError(Exception)`
- `AudioService(config: AppConfig)`
  - `fetch_audio(expression: str, reading: str = "", output_dir: Path | None = None) -> Path`
    - Tries configured source (`auto`: JPod101 -> VOICEVOX if running -> Google Translate TTS `ja`) and saves `.mp3`/`.wav` file.
  - `play_audio(path: Path | str) -> None`
    - Non-blocking playback via `mpv --no-video`, `pw-play`, `paplay`, or `ffplay`.
  - `start_recording(output_path: Path | None = None) -> RecordingSession`
    - Optional microphone recording via `pw-record` or `ffmpeg` (for custom pronunciation recording!).

## 6. `lapis_miner.bridge` (Owner: `services-core`)

Public exports in `lapis_miner.bridge`:
- `BridgeServer(host: str, port: int, lookup_fn: Callable[[str], LookupResult], on_capture: Callable[[CapturePayload], None], on_quick_add: Callable[[CapturePayload], dict[str, Any]] | None = None)`
  - Background threaded `http.server.ThreadingHTTPServer` with CORS headers (`Access-Control-Allow-Origin: *`, `OPTIONS` preflight support).
  - Endpoints:
    - `GET /api/health` -> `{"ok": true, "app": "lapis-miner", "version": "0.1.0"}`
    - `GET /api/lookup?text=...` (and `POST /api/lookup` with `{"text": "...", "offset": 0}`) -> `LookupResult.to_dict()`
    - `POST /api/capture` with `{"expression": "...", "sentence": "...", "reading": "...", "definition": "...", "url": "...", "title": "...", "is_sentence": false}` -> invokes `on_capture(CapturePayload)` and returns `{"ok": true}`
    - `POST /api/quick-add` (optional quick add from extension) -> invokes `on_quick_add` if provided.
  - `start() -> None` / `stop() -> None` / `is_running: bool`
