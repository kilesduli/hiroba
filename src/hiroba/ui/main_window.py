"""Compact GTK4 + Libadwaita main window orchestrator for Hiroba."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk

from hiroba.hotkeys import format_accel_human
from hiroba.models import (
    CardType,
    LookupResult,
    PitchAccentEntry,
    SentenceToken,
)
from hiroba.ui.async_runner import AsyncTaskRunner
from hiroba.ui.main import (
    CARD_TYPE_ITEMS,
    _AddedNoteUndoEntry,
    _InFlightAudioFetch,
    MainWindowAnkiWorkflowMixin,
    MainWindowAudioMixin,
    MainWindowCaptureActionsMixin,
    MainWindowLayoutMixin,
    MainWindowLookupDrawerMixin,
    MainWindowSentenceTokensMixin,
    _get_text,
    _set_text,
    load_css,
)
from hiroba.ui.services import (
    UIServices,
    default_run_async,
    safe_build_furigana,
    safe_format_pitch_fields,
    safe_parse_pitch_hint,
)

__all__ = [
    "CARD_TYPE_ITEMS",
    "MainWindow",
    "_get_text",
    "_set_text",
    "load_css",
]

logger = logging.getLogger(__name__)


class MainWindow(
    MainWindowLayoutMixin,
    MainWindowAudioMixin,
    MainWindowSentenceTokensMixin,
    MainWindowLookupDrawerMixin,
    MainWindowCaptureActionsMixin,
    MainWindowAnkiWorkflowMixin,
    Adw.ApplicationWindow,
):
    """Compact GTK4 + Libadwaita Anki Lapis & English card maker window."""

    def __init__(
        self,
        services: UIServices | None = None,
        application: Adw.Application | None = None,
        auto_refresh_anki: bool = True,
    ) -> None:
        super().__init__(application=application)
        load_css()

        self.services = services or UIServices()
        self.config = self.services.config
        self._destroyed = False
        self._tasks = AsyncTaskRunner(
            is_alive=lambda: not self._destroyed,
            run_async_getter=lambda: (
                None if self.services.run_async is default_run_async else self.services.run_async
            ),
        )

        # Internal state
        self._furigana_manual = False
        self._updating_furigana = False
        self._reading_auto_filled = False
        self._updating_reading = False
        self._dup_timeout_id: int | None = None
        self._anki_connected = False
        self._anki_version: int | None = None
        self._busy_count = 0

        # Active media & Lapis metadata state
        self._audio_path: str | None = None
        self._audio_attached_source: str | None = None
        self._audio_attached_expr: str = ""
        self._audio_attached_reading: str = ""
        self._recorded_audio_path: str | None = None
        self._last_audio_key: tuple[str, str, str] | None = None
        self._current_audio_source: str = self._default_concrete_audio_source()
        self._audio_source_overridden: bool = False
        self._inflight_audio_fetch: _InFlightAudioFetch | None = None
        self._audio_cleared_by_user: bool = False
        self._recording_session: Any | None = None
        self._picture_path: str | None = None
        self._pitch_position_html: str = ""
        self._pitch_categories: str = ""
        self._updating_pitch: bool = False
        self._pitch_is_verb_or_adj: bool = False
        self._frequency_html: str = ""
        self._freq_sort: str = ""
        self._duplicate_note_ids: list[int] = []
        self._duplicate_allow_auto: bool = False
        self._last_dup_dialog: Any | None = None
        self._last_lookup: LookupResult | None = None
        self._sense_pick_buttons: list[tuple[Gtk.Button, str]] = []
        self._sentence_tokens: list[SentenceToken] = []
        self._token_buttons: list[Gtk.Button | None] = []
        self._selected_token_range: tuple[int, int] | None = None
        self._updating_sentence: bool = False
        self._sentence_token_timeout_id: int | None = None
        self._language_mode: str = "ja"  # "ja" | "en"
        self._settings_window: Any | None = None
        self._log_window: Any | None = None
        self._anki_poll_interval_sec: int = 4
        self._anki_poll_timeout_id: int | None = None
        self._anki_poll_in_flight: bool = False
        self._anki_decks_loaded: bool = False
        self._anki_undo_stack: list[_AddedNoteUndoEntry] = []
        self._undone_note_ids: set[int] = set()
        self._post_add_form_fingerprint: tuple[str, ...] | None = None
        self._undo_in_flight: bool = False

        # Window geometry & styling
        self.set_title("Hiroba")
        self.add_css_class("lapis-main-window")
        self.set_size_request(380, 500)
        self.set_default_size(
            max(380, int(self.config.window_width or 460)),
            max(500, int(self.config.window_height or 640)),
        )

        self._build_ui()
        self._setup_shortcuts()
        self._apply_initial_config()

        self.connect("close-request", self._on_close_request)
        self.connect("destroy", self._on_destroy)

        if auto_refresh_anki and self.services.anki is not None:
            self.connect("notify::visible", self._on_window_visibility_or_focus)
            self.connect("notify::is-active", self._on_window_visibility_or_focus)
            self.refresh_anki_status()
            self._start_anki_status_polling()

    @staticmethod
    def _is_ctrl_z_accel(accel: str) -> bool:
        """Return True when ``accel`` is plain Ctrl+Z (which overlaps GTK text-entry undo)."""
        raw = (accel or "").strip()
        if not raw:
            return False
        ok, keyval, mods = Gtk.accelerator_parse(raw)
        if not ok or keyval == 0:
            return False
        return (
            Gdk.keyval_to_lower(keyval) == Gdk.KEY_z
            and mods == Gdk.ModifierType.CONTROL_MASK
        )

    def _setup_shortcuts(self) -> None:
        self._shortcut_controller: Gtk.ShortcutController | None = None
        self._undo_shortcut_controller: Gtk.ShortcutController | None = None
        self.reload_shortcuts()

    def reload_shortcuts(self) -> None:
        """Bind or rebind in-window keyboard shortcuts from self.config."""
        if self._shortcut_controller is not None:
            self.remove_controller(self._shortcut_controller)
            self._shortcut_controller = None
        if self._undo_shortcut_controller is not None:
            self.remove_controller(self._undo_shortcut_controller)
            self._undo_shortcut_controller = None

        controller = Gtk.ShortcutController()
        controller.set_scope(Gtk.ShortcutScope.MANAGED)

        def _clear_with_toast() -> None:
            self.clear_fields()
            self.show_toast("已清空当前卡片")

        bindings: list[tuple[str, Callable[[], Any]]] = [
            (self.config.shortcut_clear, _clear_with_toast),
            (self.config.shortcut_add_note, self.trigger_add_to_anki),
            ("<Control>KP_Enter", self.trigger_add_to_anki),
            (self.config.shortcut_focus_expr, self.focus_expression),
            (self.config.shortcut_llm_analyze, self.trigger_llm_analyze),
            (self.config.shortcut_ocr_screenshot, self.trigger_screenshot_ocr),
            (self.config.shortcut_ocr_clipboard, self.trigger_clipboard_ocr),
            (self.config.shortcut_clipboard_text, self.trigger_clipboard_text_capture),
            ("<Control><Shift>l", self.open_logs),
            ("<Control>q", self._trigger_quit),
        ]
        for accel, callback in bindings:
            raw = (accel or "").strip()
            if not raw:
                continue
            trigger = Gtk.ShortcutTrigger.parse_string(raw)
            if trigger is None:
                continue
            action = Gtk.CallbackAction.new(lambda _w, _a, cb=callback: (cb(), True)[1])
            controller.add_shortcut(Gtk.Shortcut.new(trigger, action))

        self._shortcut_controller = controller
        self.add_controller(controller)

        # Bind post-add undo in CAPTURE phase so Ctrl+Z works right after adding to Anki
        # (even while focus is on expression_entry), while returning False to let GTK handle
        # normal text editing undo whenever the user is editing text.
        undo_raw = (getattr(self.config, "shortcut_undo_add", "<Control>z") or "").strip()
        if undo_raw:
            undo_trigger = Gtk.ShortcutTrigger.parse_string(undo_raw)
            if undo_trigger is not None:
                undo_ctrl = Gtk.ShortcutController()
                undo_ctrl.set_scope(Gtk.ShortcutScope.MANAGED)
                undo_ctrl.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
                is_ctrl_z = self._is_ctrl_z_accel(undo_raw)
                undo_action = Gtk.CallbackAction.new(
                    lambda _w, _a, cz=is_ctrl_z: bool(
                        self._on_undo_shortcut_activated(is_ctrl_z=cz)
                    )
                )
                undo_ctrl.add_shortcut(Gtk.Shortcut.new(undo_trigger, undo_action))
                self._undo_shortcut_controller = undo_ctrl
                self.add_controller(undo_ctrl)

        # Keep button tooltips synchronized with current shortcuts
        clear_hint = format_accel_human(self.config.shortcut_clear)
        add_hint = format_accel_human(self.config.shortcut_add_note)
        llm_hint = format_accel_human(self.config.shortcut_llm_analyze)
        ocr_s_hint = format_accel_human(self.config.shortcut_ocr_screenshot)
        ocr_c_hint = format_accel_human(self.config.shortcut_ocr_clipboard)
        if hasattr(self, "clear_btn"):
            self.clear_btn.set_tooltip_text(f"清空所有字段 ({clear_hint})")
        if hasattr(self, "add_btn"):
            self.add_btn.set_tooltip_text(f"添加到 Anki ({add_hint})")
        if hasattr(self, "llm_btn"):
            self.llm_btn.set_tooltip_text(f"使用 LLM 补全读音与释义 ({llm_hint})")
        if hasattr(self, "screenshot_ocr_btn"):
            self.screenshot_ocr_btn.set_tooltip_text(f"区域截图 OCR 取词/取句 ({ocr_s_hint})")
        if hasattr(self, "clipboard_ocr_btn"):
            self.clipboard_ocr_btn.set_tooltip_text(f"剪贴板图片 OCR ({ocr_c_hint})")
        if hasattr(self, "undo_btn"):
            self._sync_undo_button()

    def _apply_initial_config(self) -> None:
        try:
            default_ct = CardType(self.config.default_card_type)
        except ValueError:
            default_ct = CardType.VOCAB
        self.set_card_type(default_ct)
        self.set_selected_deck(self.config.default_deck or "japanese")
        self.tags_entry.set_text(" ".join(self.config.default_tags or ["hiroba"]))
        self.picture_attach_check.set_active(bool(self.config.ocr_attach_screenshot))

    def _trigger_quit(self) -> None:
        app = self.get_application()
        if app is not None and hasattr(app, "quit_app"):
            app.quit_app()  # type: ignore[attr-defined]
        else:
            self.close()

    def destroy(self) -> None:
        self._on_destroy()
        super().destroy()

    def _stop_active_timers_and_recording(self) -> None:
        if self._dup_timeout_id is not None:
            GLib.source_remove(self._dup_timeout_id)
            self._dup_timeout_id = None
        if self._sentence_token_timeout_id is not None:
            GLib.source_remove(self._sentence_token_timeout_id)
            self._sentence_token_timeout_id = None
        if self._recording_session is not None:
            try:
                self._recording_session.stop()
            except Exception:
                pass
            self._recording_session = None

    def _on_destroy(self, *_args: Any) -> None:
        self._destroyed = True
        self._tasks.invalidate_all()
        self._stop_anki_status_polling()
        self._stop_active_timers_and_recording()

    def _on_close_request(self, *_args: Any) -> bool:
        self._stop_active_timers_and_recording()

        w = self.get_width()
        h = self.get_height()
        if w >= 320 and h >= 400:
            self.config.window_width = w
            self.config.window_height = h
            try:
                self.config.save()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to persist window size on close: %s", exc)
        return False

    def focus_expression(self) -> None:
        self.expression_entry.grab_focus()
        self.expression_entry.select_region(0, -1)

    def show_toast(
        self,
        message: str,
        timeout: int = 3,
        *,
        button_label: str | None = None,
        on_button_clicked: Callable[[], Any] | None = None,
    ) -> Adw.Toast:
        toast = Adw.Toast.new(message)
        toast.set_timeout(timeout)
        if button_label:
            toast.set_button_label(button_label)
            if on_button_clicked is not None:
                toast.connect("button-clicked", lambda *_args: on_button_clicked())
        self.toast_overlay.add_toast(toast)
        return toast

    def _set_busy(self, busy: bool, message: str | None = None) -> None:
        self._busy_count = max(0, self._busy_count + (1 if busy else -1))
        active = self._busy_count > 0
        self.spinner.set_visible(active)
        if message is not None:
            self.status_label.set_text(message)
        elif not active:
            self.status_label.set_text("就绪")

    def get_card_type(self) -> CardType:
        active = self.card_type_group.get_active_name() or CardType.VOCAB.value
        try:
            return CardType(active)
        except ValueError:
            return CardType.VOCAB

    def set_card_type(self, card_type: CardType | str) -> None:
        value = card_type.value if isinstance(card_type, CardType) else str(card_type)
        self.card_type_group.set_active_name(value)

    def get_selected_deck(self) -> str:
        idx = self.deck_dropdown.get_selected()
        if idx != Gtk.INVALID_LIST_POSITION and idx < self.deck_model.get_n_items():
            item = self.deck_model.get_string(idx)
            if item:
                return item
        return self.config.default_deck or "japanese"

    def set_selected_deck(self, deck_name: str) -> None:
        target = (deck_name or "").strip() or "japanese"
        for i in range(self.deck_model.get_n_items()):
            if self.deck_model.get_string(i) == target:
                self.deck_dropdown.set_selected(i)
                return
        self.deck_model.append(target)
        self.deck_dropdown.set_selected(self.deck_model.get_n_items() - 1)

    def update_decks(self, decks: list[str]) -> None:
        current = self.get_selected_deck()
        preferred = current or self.config.default_deck or "japanese"
        names = [d for d in decks if d]
        if preferred not in names:
            names.insert(0, preferred)
        self.deck_model.splice(0, self.deck_model.get_n_items(), names)
        self.set_selected_deck(preferred)

    def _active_model_name(self) -> str:
        if self._language_mode == "en":
            return (self.config.english_model or "Hiroba English").strip()
        return (self.config.default_model or "Lapis").strip()

    def get_language_mode(self) -> str:
        return self._language_mode

    def set_language_mode(self, lang: str, *, sync_deck: bool = True) -> None:
        """Switch UI, placeholders, deck, and note model between Japanese ('ja') and English ('en')."""
        target = "en" if lang == "en" else "ja"
        changed = target != self._language_mode
        self._language_mode = target
        is_en = target == "en"

        self.lang_mode_btn.set_label("英文" if is_en else "日语")
        if is_en:
            self.expression_entry.set_placeholder_text("输入英文单词、短语或句子，如 ephemeral")
            self.reading_entry.set_placeholder_text("IPA 音标，如 /ɪˈfemərəl/")
        else:
            self.expression_entry.set_placeholder_text("输入日语单词、复合词或整句，如 中国人")
            self.reading_entry.set_placeholder_text("读音 / 假名，如 ちゅうごくじん")

        self.furigana_entry.set_visible(not is_en)
        self.reset_furigana_btn.set_visible((not is_en) and self._furigana_manual)
        self.pitch_entry.set_visible(not is_en)
        self.sentence_furigana_entry.set_visible(not is_en)
        self.pos_entry.set_visible(is_en)
        self.sentence_translation_entry.set_visible(is_en)
        if is_en:
            self.pitch_badge.set_visible(False)

        if sync_deck and changed:
            target_deck = (
                (self.config.english_deck or "english")
                if is_en
                else (self.config.default_deck or "japanese")
            )
            self.set_selected_deck(target_deck)

        if changed:
            self._sync_audio_source_button()
            self._schedule_duplicate_check()

    def _auto_switch_language(self, text: str) -> str:
        """Automatically switch JA/EN mode based on ``text`` when auto_detect_language is enabled."""
        if not getattr(self.config, "auto_detect_language", True):
            return self._language_mode
        from hiroba.language import detect_language

        detected = detect_language(text, default="en" if self._language_mode == "en" else "ja")
        if detected != self._language_mode:
            self.set_language_mode(detected, sync_deck=True)
        return self._language_mode

    def _on_expression_changed(self, _entry: Gtk.Entry) -> None:
        expr = self.expression_entry.get_text().strip()
        if self._audio_attached_expr and expr != self._audio_attached_expr:
            if self._current_audio_source != "local":
                self.set_audio_attachment(None)
        if self._inflight_audio_fetch is not None and self._inflight_audio_fetch.expr != expr:
            self._tasks.invalidate("audio")
            self._inflight_audio_fetch = None
        self._audio_cleared_by_user = False
        if not expr:
            self._furigana_manual = False
            self.reset_furigana_btn.set_visible(False)
            self.dup_badge.set_visible(False)
        else:
            self._auto_switch_language(expr)
        if self._language_mode == "ja":
            self._sync_auto_furigana()
        self._schedule_duplicate_check()

    def _on_reading_changed(self, _entry: Gtk.Entry) -> None:
        if not self._updating_reading:
            self._reading_auto_filled = False
        self._sync_auto_furigana()
        if self.pitch_entry.get_text().strip():
            self._sync_pitch_from_entry()

    def _on_pitch_changed(self, _entry: Gtk.Entry) -> None:
        if self._updating_pitch:
            return
        self._sync_pitch_from_entry()

    def _sync_pitch_from_entry(self) -> None:
        raw = self.pitch_entry.get_text().strip()
        if not raw:
            self._pitch_position_html = ""
            self._pitch_categories = ""
            self.pitch_badge.set_visible(False)
            return
        reading = self.reading_entry.get_text().strip()
        entries = safe_parse_pitch_hint(
            raw,
            reading=reading,
            source="manual",
            is_verb_or_adj=self._pitch_is_verb_or_adj,
        )
        if not entries:
            self._pitch_position_html = ""
            self._pitch_categories = ""
            self.pitch_badge.set_visible(False)
            return
        self._set_pitch_entries(
            entries,
            reading,
            is_verb_or_adj=self._pitch_is_verb_or_adj,
            update_entry=False,
        )

    def _set_pitch_entries(
        self,
        pitches: list[PitchAccentEntry],
        reading: str,
        *,
        is_verb_or_adj: bool = False,
        update_entry: bool = True,
    ) -> None:
        self._pitch_is_verb_or_adj = is_verb_or_adj
        self._pitch_position_html, self._pitch_categories = safe_format_pitch_fields(
            pitches, reading, is_verb_or_adj=is_verb_or_adj
        )
        unique_positions: list[int] = []
        for p in pitches:
            if p.position >= 0 and p.position not in unique_positions:
                unique_positions.append(p.position)

        if update_entry:
            self._updating_pitch = True
            try:
                self.pitch_entry.set_text(", ".join(str(pos) for pos in unique_positions[:4]))
            finally:
                self._updating_pitch = False

        if unique_positions:
            pos_str = "/".join(f"[{pos}]" for pos in unique_positions[:3])
            self.pitch_badge.set_text(f"音调 {pos_str}")
            self.pitch_badge.set_tooltip_text(f"Lapis PitchPosition: {pos_str}")
            self.pitch_badge.set_visible(True)
        else:
            self.pitch_badge.set_visible(False)

    def _set_reading_programmatic(self, value: str, auto: bool = True) -> None:
        self._updating_reading = True
        try:
            self.reading_entry.set_text(value)
        finally:
            self._updating_reading = False
        self._reading_auto_filled = auto

    def _on_furigana_changed(self, _entry: Gtk.Entry) -> None:
        if self._updating_furigana:
            return
        expr = self.expression_entry.get_text().strip()
        reading = self.reading_entry.get_text().strip()
        expected = safe_build_furigana(expr, reading)
        current = self.furigana_entry.get_text().strip()
        self._furigana_manual = bool(current) and current != expected
        self.reset_furigana_btn.set_visible(self._furigana_manual)

    def _sync_auto_furigana(self) -> None:
        if self._furigana_manual:
            return
        expr = self.expression_entry.get_text().strip()
        reading = self.reading_entry.get_text().strip()
        generated = safe_build_furigana(expr, reading) if expr else ""
        self._set_furigana_programmatic(generated, manual=False)

    def _set_furigana_programmatic(self, value: str, manual: bool = False) -> None:
        self._updating_furigana = True
        try:
            self.furigana_entry.set_text(value)
        finally:
            self._updating_furigana = False
        self._furigana_manual = manual
        self.reset_furigana_btn.set_visible(manual)

    def reset_auto_furigana(self) -> None:
        self._furigana_manual = False
        self.reset_furigana_btn.set_visible(False)
        self._sync_auto_furigana()

    def set_picture_attachment(self, path: str | Path | None, detail: str = "") -> None:
        if path is None:
            self._picture_path = None
            self.picture_thumb.set_filename(None)
            self.picture_revealer.set_reveal_child(False)
            return
        p = Path(path)
        self._picture_path = str(p)
        if p.exists():
            self.picture_thumb.set_filename(str(p))
        self.picture_info_label.set_text(detail or p.name)
        self.picture_attach_check.set_active(bool(self.config.ocr_attach_screenshot))
        self.picture_revealer.set_reveal_child(True)

    def _clear_word_fields(self) -> None:
        """Clear word-specific fields while keeping Sentence, Picture, MiscInfo, and Token Chips."""
        self.expression_entry.set_text("")
        self.reading_entry.set_text("")
        self._set_furigana_programmatic("", manual=False)
        self.pos_entry.set_text("")
        _set_text(self.main_def_view, "")
        _set_text(self.glossary_view, "")
        self.hint_entry.set_text("")
        self._duplicate_note_ids = []
        self._duplicate_allow_auto = False

        self._pitch_position_html = ""
        self._pitch_categories = ""
        self._pitch_is_verb_or_adj = False
        self._updating_pitch = True
        try:
            self.pitch_entry.set_text("")
        finally:
            self._updating_pitch = False
        self._frequency_html = ""
        self._freq_sort = ""
        self._last_lookup = None
        self._sense_pick_buttons.clear()

        self.pitch_badge.set_visible(False)
        self.freq_badge.set_visible(False)
        self.dup_badge.set_visible(False)
        self.lookup_revealer.set_reveal_child(False)
        self._tasks.invalidate("audio")
        self._inflight_audio_fetch = None
        self._audio_cleared_by_user = False
        self.set_audio_attachment(None)
        self._recorded_audio_path = None
        self._audio_source_overridden = False
        self._current_audio_source = self._default_concrete_audio_source()
        self._sync_audio_source_button()

    def clear_fields(self) -> None:
        self._tasks.invalidate("lookup")
        self._tasks.invalidate("llm")
        self._tasks.invalidate("audio")
        self._tasks.invalidate("dup")
        self._clear_word_fields()
        self._set_sentence_programmatic("")
        self.sentence_furigana_entry.set_text("")
        self.sentence_translation_entry.set_text("")
        self._clear_sentence_tokens()
        self.misc_info_entry.set_text("")
        self.set_picture_attachment(None)
        self.status_label.set_text("已清空")
        self.focus_expression()

    def open_logs(self) -> Any:
        from hiroba.ui.log_window import LogWindow

        existing = getattr(self, "_log_window", None)
        if existing is not None and existing.get_visible():
            existing.present()
            return existing

        win: Any = None

        def _clear_log_ref(*_args: Any) -> bool:
            if getattr(self, "_log_window", None) is win:
                self._log_window = None
            return False

        win = LogWindow(transient_for=self, on_closed=_clear_log_ref)
        win.connect("close-request", _clear_log_ref)
        win.connect("destroy", _clear_log_ref)
        self._log_window = win
        win.present()
        return win

    def open_settings(self) -> Any:
        from hiroba.ui.settings_window import SettingsWindow

        existing = getattr(self, "_settings_window", None)
        if existing is not None and existing.get_visible():
            existing.present()
            return existing

        win: Any = None

        def _clear_ref(*_args: Any) -> bool:
            if getattr(self, "_settings_window", None) is win:
                self._settings_window = None
            return False

        win = SettingsWindow(
            services=self.services,
            transient_for=self,
            on_saved=self._on_settings_saved,
            on_audio_sources_changed=self._on_audio_sources_changed,
            on_closed=_clear_ref,
        )
        win.connect("close-request", _clear_ref)
        win.connect("destroy", _clear_ref)
        self._settings_window = win
        win.present()
        return win

    def _on_audio_sources_changed(self, new_config: Any) -> None:
        """Lightweight sync when audio source switches/order change inside SettingsWindow."""
        self.config = new_config
        self._last_audio_key = None
        if not self._audio_source_overridden:
            self._current_audio_source = self._default_concrete_audio_source()
        self._sync_audio_source_button()

    def _on_settings_saved(self, new_config: Any) -> None:
        self.config = new_config
        target_deck = (
            (self.config.english_deck or "english")
            if self._language_mode == "en"
            else (self.config.default_deck or "japanese")
        )
        self.set_selected_deck(target_deck)
        self.tags_entry.set_text(" ".join(self.config.default_tags or ["hiroba"]))
        self.picture_attach_check.set_active(bool(self.config.ocr_attach_screenshot))
        self._last_audio_key = None
        if not self._audio_source_overridden:
            self._current_audio_source = self._default_concrete_audio_source()
        self._sync_audio_source_button()
        self.reload_shortcuts()
        if self.services.on_config_changed is not None:
            self.services.on_config_changed(self.config)
        self.refresh_anki_status()
        self.show_toast("设置已保存")

    @staticmethod
    def _clear_box(box: Gtk.Box) -> None:
        child = box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            box.remove(child)
            child = nxt
