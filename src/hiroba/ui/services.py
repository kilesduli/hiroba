"""Service container and backwards-compatible UI helper adapters for Hiroba."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from hiroba.config import AppConfig
from hiroba.formatting import (
    extract_local_mdx_audio,
    safe_build_furigana,
    safe_format_frequency_fields,
    safe_format_glossary_html,
    safe_format_pitch_fields,
    safe_parse_pitch_hint,
    summarize_compound_result,
    summarize_entry_text,
)
from hiroba.services.backfill import (
    backfill_hiroba_pitch_accents,
    backfill_hiroba_pitch_and_audio,
)
from hiroba.services.enrichment import (
    attach_audio_to_anki_note,
    resolve_audio_field_name,
    resolve_word_audio_file,
)
from hiroba.ui.protocols import (
    AnkiClientProtocol,
    AudioServiceProtocol,
    DictionaryDBProtocol,
    LLMClientProtocol,
    LookupEngineProtocol,
)

__all__ = [
    "UIServices",
    "attach_audio_to_anki_note",
    "backfill_hiroba_pitch_accents",
    "backfill_hiroba_pitch_and_audio",
    "default_capture_screenshot",
    "default_clipboard_image",
    "default_clipboard_text",
    "default_detect_audio_sources",
    "default_detect_ocr_backends",
    "default_run_async",
    "default_run_ocr",
    "extract_local_mdx_audio",
    "resolve_audio_field_name",
    "resolve_word_audio_file",
    "safe_build_furigana",
    "safe_format_frequency_fields",
    "safe_format_glossary_html",
    "safe_format_pitch_fields",
    "safe_parse_pitch_hint",
    "summarize_compound_result",
    "summarize_entry_text",
]


def default_run_async(
    fn: Callable[[], Any],
    on_success: Callable[[Any], None] | None = None,
    on_error: Callable[[Exception], None] | None = None,
) -> None:
    """Run blocking work on the bounded worker pool and dispatch callbacks via GLib.idle_add."""
    from gi.repository import GLib

    from hiroba.ui.async_runner import get_shared_executor

    def _worker() -> None:
        try:
            res = fn()
        except Exception as exc:  # noqa: BLE001
            if on_error is not None:
                GLib.idle_add(lambda e=exc: (on_error(e), False)[1])
            else:
                logging.getLogger(__name__).warning("Unhandled async worker error: %s", exc)
        else:
            if on_success is not None:
                GLib.idle_add(lambda r=res: (on_success(r), False)[1])

    get_shared_executor().submit(_worker)


def default_detect_ocr_backends(config: AppConfig) -> list[dict[str, Any]]:
    try:
        from hiroba.ocr import detect_available_backends

        return detect_available_backends(config)
    except Exception:
        return [
            {
                "id": "vision_llm",
                "name": "Vision LLM (OpenAI 兼容)",
                "available": bool(config.llm_api_key),
                "detail": "已配置 API Key" if config.llm_api_key else "未配置 LLM API Key",
            },
            {
                "id": "tesseract",
                "name": "Tesseract OCR",
                "available": False,
                "detail": "OCR 模块未加载",
            },
        ]


def default_capture_screenshot() -> Path:
    from hiroba.ocr import capture_area_screenshot

    return capture_area_screenshot()


def default_clipboard_image() -> Path | None:
    from hiroba.ocr import get_clipboard_image

    return get_clipboard_image()


def default_clipboard_text() -> str | None:
    from hiroba.ocr import get_clipboard_text

    return get_clipboard_text()


def default_run_ocr(image_path: Path | str, config: AppConfig, backend: str | None = None) -> Any:
    from hiroba.ocr import run_ocr

    return run_ocr(image_path, config, backend=backend)


def default_detect_audio_sources(config: AppConfig) -> dict[str, dict[str, Any]]:
    try:
        from hiroba.audio import detect_available_audio_sources

        return detect_available_audio_sources(config)
    except Exception:
        return {}


@dataclass
class UIServices:
    """Dependency-injection bundle connecting MainWindow / SettingsWindow to backends."""

    config: AppConfig = field(default_factory=AppConfig)
    db: DictionaryDBProtocol | Any | None = None
    lookup_engine: LookupEngineProtocol | Any | None = None
    anki: AnkiClientProtocol | Any | None = None
    llm: LLMClientProtocol | Any | None = None
    audio: AudioServiceProtocol | Any | None = None
    bridge: Any | None = None
    ocr_capture_fn: Callable[[], Path] = default_capture_screenshot
    ocr_clipboard_fn: Callable[[], Path | None] = default_clipboard_image
    clipboard_text_fn: Callable[[], str | None] = default_clipboard_text
    ocr_run_fn: Callable[[Path | str, AppConfig, str | None], Any] = default_run_ocr
    ocr_detect_fn: Callable[[AppConfig], list[dict[str, Any]]] = default_detect_ocr_backends
    audio_detect_fn: Callable[[AppConfig], dict[str, dict[str, Any]]] = default_detect_audio_sources
    on_config_changed: Callable[[AppConfig], None] | None = None
    run_async: Callable[
        [Callable[[], Any], Callable[[Any], None] | None, Callable[[Exception], None] | None],
        None,
    ] = default_run_async
