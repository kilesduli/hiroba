"""Configuration management for Hiroba."""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from hiroba.net import normalize_priority_order

logger = logging.getLogger(__name__)

_LEGACY_OCR_BACKENDS: tuple[str, ...] = ("manga_ocr", "rapidocr", "vision_llm", "tesseract")
_LEGACY_AUDIO_SOURCES: tuple[str, ...] = ("jpod101", "voicevox", "google_tts")


def get_config_dir() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    d = base / "hiroba"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_data_dir() -> Path:
    base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    d = base / "hiroba"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_cache_dir() -> Path:
    base = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    d = base / "hiroba"
    d.mkdir(parents=True, exist_ok=True)
    return d


@dataclass
class AppConfig:
    """Persistent user settings stored as JSON."""

    # AnkiConnect
    ankiconnect_url: str = "http://127.0.0.1:8765"
    ankiconnect_api_key: str = ""
    default_deck: str = "japanese"
    default_model: str = "Lapis"
    english_deck: str = "english"
    english_model: str = "Hiroba English"
    auto_detect_language: bool = True
    default_tags: list[str] = field(default_factory=lambda: ["hiroba"])
    default_card_type: str = "vocab"  # vocab | word_and_sentence | sentence | click | audio

    # LLM API (OpenAI-compatible)
    llm_base_url: str = "https://api.openai.com/v1"
    llm_api_key: str = ""
    llm_model: str = "gpt-4o-mini"
    llm_vision_model: str = ""  # falls back to llm_model when empty
    llm_target_lang: str = "简体中文"
    llm_temperature: float = 0.2
    llm_timeout: int = 45
    llm_auto_pitch_after_add: bool = True
    llm_auto_translate_sentence_after_add: bool = True

    # OCR
    ocr_backend: str = "auto"  # legacy override; "auto" uses ocr_backend_order + ocr_enabled_backends
    ocr_backend_order: list[str] = field(
        default_factory=lambda: ["manga_ocr", "rapidocr", "vision_llm", "tesseract"]
    )
    ocr_enabled_backends: list[str] = field(
        default_factory=lambda: ["manga_ocr", "rapidocr", "vision_llm", "tesseract"]
    )
    ocr_tesseract_lang: str = "jpn+jpn_vert+eng"
    ocr_attach_screenshot: bool = True

    # Audio
    audio_source: str = "auto"  # legacy override; "auto" uses audio_source_order + audio_enabled_sources
    audio_source_order: list[str] = field(
        default_factory=lambda: ["jpod101", "voicevox", "google_tts"]
    )
    audio_enabled_sources: list[str] = field(
        default_factory=lambda: ["jpod101", "voicevox", "google_tts"]
    )
    audio_auto_play_on_fetch: bool = False
    english_accent: str = "us"  # "us" | "gb"
    voicevox_url: str = "http://127.0.0.1:50021"
    voicevox_speaker: int = 1

    # Local HTTP Bridge for Browser Extension
    bridge_enabled: bool = True
    bridge_host: str = "127.0.0.1"
    bridge_port: int = 18765
    bridge_token: str = ""

    # Dictionary scan directories (path-mounted MDX folders) & tokenizer / POS engines
    mdx_folders: list[str] = field(default_factory=list)
    use_morphological_tokenizer: bool = True
    use_english_pos_tagger: bool = True

    # In-window keyboard shortcuts (GTK accelerator format)
    shortcut_clear: str = "<Alt>r"
    shortcut_add_note: str = "<Control>Return"
    shortcut_undo_add: str = "<Control>z"
    shortcut_focus_expr: str = "<Control>l"
    shortcut_llm_analyze: str = "<Control><Shift>a"
    shortcut_ocr_screenshot: str = "<Control><Shift>s"
    shortcut_ocr_clipboard: str = "<Control><Shift>v"
    shortcut_clipboard_text: str = "<Alt>c"

    # System-wide global shortcuts (synced to GNOME custom keybindings)
    global_shortcut_clipboard_text: str = "<Alt><Shift>c"
    global_shortcut_ocr_screenshot: str = "<Alt><Shift>s"
    global_shortcut_ocr_clipboard: str = "<Alt><Shift>v"
    global_shortcut_toggle_window: str = "<Alt><Shift>h"

    # UI & Background Resident Tray
    window_width: int = 460
    window_height: int = 640
    always_on_top: bool = False
    enable_tray: bool = True
    minimize_to_tray: bool = True

    @property
    def db_path(self) -> Path:
        return get_data_dir() / "dictionaries.db"

    @classmethod
    def config_path(cls) -> Path:
        return get_config_dir() / "config.json"

    @classmethod
    def load(cls, path: Path | None = None) -> "AppConfig":
        cfg_path = path or cls.config_path()
        if not cfg_path.exists() and path is None:
            # Smoothly migrate settings if user previously ran lapis-miner
            legacy = (
                Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
                / "lapis-miner"
                / "config.json"
            )
            if legacy.exists():
                cfg_path = legacy
        if not cfg_path.exists():
            return cls()
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("Config root must be a JSON object")
            valid = {f for f in cls.__dataclass_fields__}
            filtered = {k: v for k, v in data.items() if k in valid}
            cfg = cls(**filtered)

            # Migrate legacy concrete ocr_backend / audio_source overrides cleanly into
            # ordered priority lists while keeping explicit "none" intact.
            raw_ocr = (cfg.ocr_backend or "auto").strip().lower()
            if raw_ocr in _LEGACY_OCR_BACKENDS:
                cfg.ocr_backend_order = normalize_priority_order(
                    [raw_ocr, *(cfg.ocr_backend_order or [])],
                    _LEGACY_OCR_BACKENDS,
                )
                if "ocr_enabled_backends" not in filtered:
                    cfg.ocr_enabled_backends = [raw_ocr]
                elif raw_ocr not in {
                    str(x).strip().lower() for x in (cfg.ocr_enabled_backends or [])
                }:
                    cfg.ocr_enabled_backends = [raw_ocr, *list(cfg.ocr_enabled_backends or [])]
                cfg.ocr_backend = "auto"

            raw_audio = (cfg.audio_source or "auto").strip().lower()
            if raw_audio in _LEGACY_AUDIO_SOURCES:
                cfg.audio_source_order = normalize_priority_order(
                    [raw_audio, *(cfg.audio_source_order or [])],
                    _LEGACY_AUDIO_SOURCES,
                )
                if "audio_enabled_sources" not in filtered:
                    cfg.audio_enabled_sources = [raw_audio]
                elif raw_audio not in {
                    str(x).strip().lower() for x in (cfg.audio_enabled_sources or [])
                }:
                    cfg.audio_enabled_sources = [raw_audio, *list(cfg.audio_enabled_sources or [])]
                cfg.audio_source = "auto"

            return cfg
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to load config from %s: %s", cfg_path, exc)
            try:
                backup = cfg_path.with_name(f"{cfg_path.name}.corrupt.{int(time.time())}")
                os.replace(cfg_path, backup)
                logger.warning("Backed up unreadable config file to %s", backup)
            except OSError:
                pass
            return cls()

    def save(self, path: Path | None = None) -> Path:
        cfg_path = path or self.config_path()
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(asdict(self), ensure_ascii=False, indent=2)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{cfg_path.name}.",
            suffix=".tmp",
            dir=str(cfg_path.parent),
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            os.replace(tmp_path, cfg_path)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return cfg_path
