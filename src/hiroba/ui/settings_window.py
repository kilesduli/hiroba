"""Libadwaita PreferencesWindow for Hiroba configuration and dictionary management."""

from __future__ import annotations

import logging
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk

from hiroba.config import AppConfig
from hiroba.models import CardType
from hiroba.ui.async_runner import AsyncTaskRunner
from hiroba.ui.main.helpers import CARD_TYPE_ITEMS, load_css
from hiroba.ui.services import UIServices, default_run_async
from hiroba.ui.settings import (
    SettingsAnkiLlmMixin,
    SettingsDictionaryMixin,
    SettingsOcrAudioMixin,
    SettingsShortcutsMixin,
)

logger = logging.getLogger(__name__)


class SettingsWindow(
    SettingsAnkiLlmMixin,
    SettingsDictionaryMixin,
    SettingsOcrAudioMixin,
    SettingsShortcutsMixin,
    Adw.PreferencesWindow,
):
    """5-tab Libadwaita preferences window for Anki, LLM, Dictionaries, OCR/Audio/Bridge, and Shortcuts."""

    def __init__(
        self,
        services: UIServices | None = None,
        transient_for: Gtk.Window | None = None,
        on_saved: Callable[[AppConfig], None] | None = None,
        on_audio_sources_changed: Callable[[AppConfig], None] | None = None,
    ) -> None:
        super().__init__(transient_for=transient_for, modal=transient_for is not None)
        load_css()

        self.services = services or UIServices()
        self._live_config = self.services.config
        self.config = deepcopy(self._live_config)
        self._on_saved = on_saved
        self._on_audio_sources_changed = on_audio_sources_changed
        self._destroyed = False
        self._tasks = AsyncTaskRunner(
            is_alive=lambda: not self._destroyed,
            run_async_getter=lambda: (
                None if self.services.run_async is default_run_async else self.services.run_async
            ),
        )
        self._dict_rows: list[Gtk.Widget] = []
        self._folder_rows: list[Gtk.Widget] = []
        self._ocr_status_rows: list[Gtk.Widget] = []
        self._audio_source_rows: list[Gtk.Widget] = []
        self._shortcut_values: dict[str, str] = {}
        self._shortcut_buttons: dict[str, Gtk.ToggleButton] = {}
        self._applying_preset = False

        self.set_title("Hiroba 设置")
        self.set_default_size(580, 600)
        self.set_search_enabled(True)

        self._build_anki_page()
        self._build_llm_page()
        self._build_yomitan_page()
        self._build_ocr_audio_page()
        self._build_shortcuts_page()

        self.connect("close-request", self._on_close_request)
        self.connect("destroy", self._on_destroy)

    def apply_to_config(self) -> AppConfig:
        """Read all form values back into self.config."""
        self.config.ankiconnect_url = self.anki_url_row.get_text().strip() or "http://127.0.0.1:8765"
        self.config.ankiconnect_api_key = self.anki_key_row.get_text().strip()
        self.config.default_deck = self.default_deck_row.get_text().strip() or "japanese"
        self.config.default_model = self.default_model_row.get_text().strip() or "Lapis"
        self.config.auto_detect_language = bool(self.auto_detect_lang_row.get_active())
        self.config.english_deck = self.english_deck_row.get_text().strip() or "english"
        self.config.english_model = self.english_model_row.get_text().strip() or "Hiroba English"

        ct_idx = self.default_card_type_row.get_selected()
        if 0 <= ct_idx < len(CARD_TYPE_ITEMS):
            self.config.default_card_type = CARD_TYPE_ITEMS[ct_idx][0].value
        else:
            self.config.default_card_type = CardType.VOCAB.value

        tags = [t for t in self.default_tags_row.get_text().split() if t]
        self.config.default_tags = tags

        # LLM
        self.config.llm_base_url = (
            self.llm_base_url_row.get_text().strip() or "https://api.openai.com/v1"
        )
        self.config.llm_api_key = self.llm_api_key_row.get_text().strip()
        self.config.llm_model = self.llm_model_row.get_text().strip() or "gpt-4o-mini"
        self.config.llm_vision_model = self.llm_vision_model_row.get_text().strip()
        lang_idx = self.llm_lang_row.get_selected()
        if 0 <= lang_idx < len(self._target_langs):
            self.config.llm_target_lang = self._target_langs[lang_idx]
        self.config.llm_auto_pitch_after_add = bool(self.llm_auto_pitch_row.get_active())
        self.config.llm_auto_translate_sentence_after_add = bool(
            self.llm_auto_translate_sentence_row.get_active()
        )

        # OCR (drag-order + enable switches; preserve explicit 'none' override)
        if self.config.ocr_backend != "none":
            self.config.ocr_backend = "auto"
        self.config.ocr_backend_order = list(self._ocr_order)
        self.config.ocr_enabled_backends = [
            bid for bid in self._ocr_order if bid in self._ocr_enabled
        ]
        self.config.ocr_tesseract_lang = (
            self._tesseract_lang_value.strip() or "jpn+jpn_vert+eng"
        )
        self.config.ocr_attach_screenshot = bool(self.ocr_attach_row.get_active())

        # Audio (drag-order + enable switches; preserve explicit 'none' override)
        if self.config.audio_source != "none":
            self.config.audio_source = "auto"
        self.config.audio_source_order = list(self._audio_order)
        self.config.audio_enabled_sources = [
            sid for sid in self._audio_order if sid in self._audio_enabled
        ]
        self.config.audio_auto_play_on_fetch = bool(self.audio_auto_play_row.get_active())
        acc_idx = self.english_accent_row.get_selected()
        self.config.english_accent = (
            self._english_accent_codes[acc_idx]
            if 0 <= acc_idx < len(self._english_accent_codes)
            else "us"
        )
        self.config.voicevox_url = (
            self._voicevox_url_value.strip() or "http://127.0.0.1:50021"
        )
        self.config.voicevox_speaker = int(self._voicevox_speaker_value)

        # Dictionary tokenizer & English POS engine
        self.config.use_morphological_tokenizer = bool(self.use_morph_tok_row.get_active())
        self.config.use_english_pos_tagger = bool(self.use_en_pos_row.get_active())

        # Bridge
        self.config.bridge_enabled = bool(self.bridge_enable_row.get_active())
        self.config.bridge_port = int(self.bridge_port_row.get_value())
        self.config.bridge_token = self.bridge_token_row.get_text().strip()

        # Tray & Background Resident
        self.config.enable_tray = bool(self.enable_tray_row.get_active())
        self.config.minimize_to_tray = bool(self.minimize_to_tray_row.get_active())

        # In-window & global shortcuts
        for field_name, accel in self._shortcut_values.items():
            if hasattr(self.config, field_name):
                setattr(self.config, field_name, accel)

        self._commit_draft_to_live()
        return self._live_config

    def _commit_draft_to_live(self) -> None:
        """Atomically copy draft config fields back onto the live shared AppConfig."""
        snapshot = deepcopy(self.config)
        self._live_config.__dict__.update(snapshot.__dict__)

    def _show_toast(self, message: str, timeout: int = 4) -> None:
        """Show a Libadwaita toast notification inside SettingsWindow."""
        toast = Adw.Toast.new(str(message))
        toast.set_timeout(int(timeout))
        self.add_toast(toast)

    def save_settings(self, path: Path | None = None) -> AppConfig:
        cfg = self.apply_to_config()
        cfg.save(path)
        if self._on_saved is not None:
            self._on_saved(cfg)
        return cfg

    def _on_destroy(self, *_args: Any) -> None:
        self._destroyed = True
        self._tasks.invalidate_all()

    def destroy(self) -> None:
        self._on_destroy()
        super().destroy()

    def _on_close_request(self, *_args: Any) -> bool:
        self._on_destroy()
        try:
            self.save_settings()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to save settings on close: %s", exc)
        return False


SettingsDialog = SettingsWindow
