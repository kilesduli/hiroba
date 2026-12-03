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
from hiroba.ui.async_runner import AsyncTaskRunner
from hiroba.ui.main.helpers import load_css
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
        on_closed: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(transient_for=transient_for, modal=transient_for is not None)
        load_css()

        self.services = services or UIServices()
        self._live_config = self.services.config
        self.config = deepcopy(self._live_config)
        self._on_saved = on_saved
        self._on_audio_sources_changed = on_audio_sources_changed
        self._on_closed = on_closed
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
        """Read all preference page values back into self.config and commit atomically."""
        self._apply_anki_llm_to_config(self.config)
        self._apply_dictionary_to_config(self.config)
        self._apply_ocr_audio_to_config(self.config)
        self._apply_shortcuts_to_config(self.config)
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
        cb = self._on_closed
        self._on_closed = None
        if cb is not None:
            cb()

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
