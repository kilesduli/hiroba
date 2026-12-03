"""Typed service Protocols for Hiroba's UI dependency injection container."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Protocol, runtime_checkable

from hiroba.models import (
    DictionaryInfo,
    LLMAnalysisResult,
    LapisNoteDraft,
    LookupResult,
    SentenceToken,
)


@runtime_checkable
class DictionaryDBProtocol(Protocol):
    def list_dictionaries(self) -> list[DictionaryInfo]: ...
    def set_enabled(self, dict_id: int, enabled: bool) -> None: ...
    def set_priority(self, dict_id: int, priority: int) -> None: ...
    def set_priorities(self, ordered_ids: list[int]) -> None: ...
    def set_language(self, dict_id: int, language: str) -> None: ...
    def delete_dictionary(self, dict_id: int) -> None: ...
    def import_zip(
        self,
        zip_path: Path | str,
        progress_cb: Callable[[float, str], None] | None = None,
    ) -> DictionaryInfo: ...
    def add_mdx(
        self,
        mdx_path: Path | str,
        progress_cb: Callable[[float, str], None] | None = None,
    ) -> DictionaryInfo: ...
    def scan_mdx_directory(
        self,
        folder_path: Path | str,
        *,
        recursive: bool = True,
        progress_cb: Callable[[float, str], None] | None = None,
    ) -> tuple[list[DictionaryInfo], list[tuple[str, str]]]: ...
    def close(self) -> None: ...


@runtime_checkable
class LookupEngineProtocol(Protocol):
    def lookup(
        self,
        text: str,
        max_results: int = 20,
        *,
        sentence: str = "",
    ) -> LookupResult: ...
    def lookup_sentence_prefix(self, sentence: str, offset: int = 0) -> LookupResult: ...
    def is_sentence(self, text: str) -> bool: ...
    def analyze_sentence_tokens(self, sentence: str) -> list[SentenceToken]: ...
    def annotate_sentence_furigana(self, sentence: str) -> str: ...


@runtime_checkable
class AnkiClientProtocol(Protocol):
    def version(self, *, timeout: float | None = None) -> int: ...
    def is_connected(self) -> bool: ...
    def deck_names(self) -> list[str]: ...
    def model_names(self) -> list[str]: ...
    def model_field_names(self, model_name: str) -> list[str]: ...
    def create_deck(self, deck_name: str) -> int: ...
    def ensure_english_model(self, model_name: str = "Hiroba English") -> bool: ...
    def find_notes(self, query: str) -> list[int]: ...
    def find_duplicates(
        self,
        expression: str,
        deck_name: str | None = None,
        model_name: str = "Lapis",
    ) -> list[int]: ...
    def notes_info(self, note_ids: list[int]) -> list[dict[str, Any]]: ...
    def store_media_file_from_path(
        self,
        path: Path | str,
        filename: str | None = None,
    ) -> str: ...
    def update_note_fields(
        self,
        note_id: int,
        fields: dict[str, str],
        model_name: str | None = None,
    ) -> None: ...
    def delete_notes(self, note_ids: list[int]) -> None: ...
    def add_lapis_note(self, draft: LapisNoteDraft, allow_duplicate: bool = False) -> int: ...


@runtime_checkable
class LLMClientProtocol(Protocol):
    def analyze_expression(
        self,
        expression: str,
        sentence: str = "",
        reading_hint: str = "",
        is_sentence: bool = False,
        language: str | None = None,
    ) -> LLMAnalysisResult: ...
    def analyze_pitch(
        self,
        expression: str,
        reading: str = "",
        sentence: str = "",
    ) -> tuple[str, bool]: ...
    def translate_sentence(
        self,
        sentence: str,
        *,
        language: str | None = None,
        target_lang: str | None = None,
    ) -> str: ...
    def test_connection(self) -> tuple[bool, str]: ...


@runtime_checkable
class AudioServiceProtocol(Protocol):
    def fetch_audio(
        self,
        expression: str,
        reading: str = "",
        output_dir: Path | None = None,
        source: str | None = None,
        lang: str = "ja",
    ) -> Path: ...
    def fetch_audio_with_source(
        self,
        expression: str,
        reading: str = "",
        output_dir: Path | None = None,
        source: str | None = None,
        lang: str = "ja",
    ) -> tuple[Path, str]: ...
    def play_audio(self, path: Path | str) -> None: ...
    def start_recording(self, output_path: Path | None = None) -> Any: ...
