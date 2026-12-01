"""Configuration management for Hiroba."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path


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

    # Dictionary scan directories (path-mounted MDX folders) & tokenizer / POS engines
    mdx_folders: list[str] = field(default_factory=list)
    use_morphological_tokenizer: bool = True
    use_english_pos_tagger: bool = True

    # In-window keyboard shortcuts (GTK accelerator format)
    shortcut_clear: str = "<Alt>r"
    shortcut_add_note: str = "<Control>Return"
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
            valid = {f for f in cls.__dataclass_fields__}
            filtered = {k: v for k, v in data.items() if k in valid}
            return cls(**filtered)
        except Exception:
            return cls()

    def save(self, path: Path | None = None) -> Path:
        cfg_path = path or self.config_path()
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(
            json.dumps(asdict(self), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return cfg_path
