"""Shared GTK4 UI helpers, constants, and CSS loader for Hiroba MainWindow."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gdk, Gtk

from hiroba.models import CardType

CARD_TYPE_ITEMS: list[tuple[CardType, str, str]] = [
    (CardType.VOCAB, "词汇", "Lapis 词汇卡 (Vocab)"),
    (CardType.WORD_AND_SENTENCE, "词+句", "Lapis 词+句卡 (Word + Sentence)"),
    (CardType.SENTENCE, "句子", "Lapis 整句卡 (Sentence)"),
    (CardType.CLICK, "点击", "Lapis 点击显示卡 (Click)"),
    (CardType.AUDIO, "音频", "Lapis 听力音频卡 (Audio)"),
]

QUICK_AUDIO_SOURCES: list[tuple[str, str, str]] = [
    ("jpod101", "JPod", "JapanesePod101 真人日语发音"),
    ("voicevox", "VVX", "VOICEVOX 本地语音合成"),
    ("google_tts", "TTS", "Google Translate 日语 TTS"),
]
_CONCRETE_AUDIO_SOURCE_IDS = frozenset(s[0] for s in QUICK_AUDIO_SOURCES)


_CSS_LOADED = False


def load_css() -> None:
    """Load the compact custom CSS stylesheet once per display."""
    global _CSS_LOADED
    if _CSS_LOADED:
        return
    display = Gdk.Display.get_default()
    if display is None:
        return
    css_path = Path(__file__).resolve().parent.parent / "style.css"
    if not css_path.exists():
        return
    provider = Gtk.CssProvider()
    provider.load_from_path(str(css_path))
    Gtk.StyleContext.add_provider_for_display(
        display,
        provider,
        Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
    )
    _CSS_LOADED = True


def _get_text(text_view: Gtk.TextView) -> str:
    buf = text_view.get_buffer()
    return buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True)


def _set_text(text_view: Gtk.TextView, text: str) -> None:
    buf = text_view.get_buffer()
    buf.set_text(text or "")


@dataclass
class _InFlightAudioFetch:
    """Tracks an active background word-audio fetch so a fast Add can reuse its result."""

    gen: int
    expr: str
    reading: str
    language: str
    req_source: str
    done: threading.Event = field(default_factory=threading.Event)
    path: Path | None = None
    actual_source: str = ""
    eff_reading: str = ""
    error: Exception | None = None


