"""Modular preference page mixins for Hiroba SettingsWindow."""

from hiroba.ui.settings.anki_llm_pages import (
    LLM_PRESETS,
    TARGET_LANGUAGES,
    SettingsAnkiLlmMixin,
)
from hiroba.ui.settings.dictionary_page import SettingsDictionaryMixin
from hiroba.ui.settings.ocr_audio_page import SettingsOcrAudioMixin
from hiroba.ui.settings.shortcuts_page import SettingsShortcutsMixin

__all__ = [
    "LLM_PRESETS",
    "TARGET_LANGUAGES",
    "SettingsAnkiLlmMixin",
    "SettingsDictionaryMixin",
    "SettingsOcrAudioMixin",
    "SettingsShortcutsMixin",
]
