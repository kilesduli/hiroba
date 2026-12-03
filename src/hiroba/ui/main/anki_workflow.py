"""AnkiConnect status polling, duplicate checks, card drafting, submission, and post-add enrichment."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk

from hiroba.hotkeys import format_accel_human
from hiroba.models import (
    CardType,
    LapisNoteDraft,
    strip_bold_tags,
)
from hiroba.services.enrichment import (
    attach_audio_to_anki_note,
    is_word_audio_enabled,
    resolve_word_audio_file,
    should_auto_translate_sentence,
)
from hiroba.ui.main.helpers import (
    _AddedNoteUndoEntry,
    _InFlightAudioFetch,
    _get_text,
    _set_text,
)
from hiroba.ui.services import safe_build_furigana

logger = logging.getLogger(__name__)

_MAX_ANKI_UNDO_HISTORY = 20


class MainWindowAnkiWorkflowMixin:
    """AnkiConnect status polling, duplicate checks, card drafting, submission, and post-add enrichment."""

    def set_anki_status(self, connected: bool, version: int | None = None, detail: str = "") -> None:
        self._anki_connected = connected
        self._anki_version = version
        self.anki_status_dot.remove_css_class("status-dot-ok")
        self.anki_status_dot.remove_css_class("status-dot-err")
        if connected:
            self.anki_status_dot.add_css_class("status-dot-ok")
            ver_txt = f"v{version}" if version is not None else "已连接"
            self.anki_status_label.set_text("Anki")
            tip = f"AnkiConnect {ver_txt} · 牌组: {self.get_selected_deck()}"
            if detail:
                tip = f"{tip} ({detail})"
            self.anki_status_btn.set_tooltip_text(tip)
        else:
            self.anki_status_dot.add_css_class("status-dot-err")
            self.anki_status_label.set_text("离线")
            tip = "AnkiConnect 未连接（点击重试）"
            if detail:
                tip = f"{tip}: {detail}"
            self.anki_status_btn.set_tooltip_text(tip)

    def _start_anki_status_polling(self) -> None:
        """Periodically probe AnkiConnect so the online/offline indicator tracks Anki lifecycle."""
        if self._anki_poll_timeout_id is not None or self._destroyed:
            return
        self._anki_poll_timeout_id = GLib.timeout_add_seconds(
            max(1, int(self._anki_poll_interval_sec)),
            self._on_anki_poll_tick,
        )

    def _stop_anki_status_polling(self) -> None:
        if self._anki_poll_timeout_id is not None:
            GLib.source_remove(self._anki_poll_timeout_id)
            self._anki_poll_timeout_id = None

    def _on_anki_poll_tick(self) -> bool:
        if self._destroyed:
            self._anki_poll_timeout_id = None
            return False
        # Skip polling while hidden in tray; notify::visible triggers an immediate refresh on show.
        if not self.get_visible():
            return True
        if self.services.anki is not None:
            self.refresh_anki_status(fetch_decks=False, probe_timeout=2.0)
        return True

    def _on_window_visibility_or_focus(self, *_args: Any) -> None:
        if self._destroyed or self.services.anki is None:
            return
        if self.get_visible():
            self.refresh_anki_status(fetch_decks=False, probe_timeout=2.0)

    def refresh_anki_status(
        self,
        *,
        fetch_decks: bool = True,
        probe_timeout: float | None = None,
    ) -> None:
        if self._destroyed:
            return
        anki = self.services.anki
        if anki is None:
            self.set_anki_status(False, detail="未配置客户端")
            return
        if self._anki_poll_in_flight:
            return

        was_connected = self._anki_connected
        need_decks = fetch_decks or (not was_connected) or (not self._anki_decks_loaded)
        self._anki_poll_in_flight = True

        def _work() -> tuple[int, list[str] | None]:
            if probe_timeout is not None:
                try:
                    ver = anki.version(timeout=probe_timeout)
                except TypeError:
                    ver = anki.version()
            else:
                ver = anki.version()
            decks = anki.deck_names() if need_decks else None
            return ver, decks

        def _ok(res: tuple[int, list[str] | None]) -> None:
            self._anki_poll_in_flight = False
            if self._destroyed:
                return
            ver, decks = res
            if decks is not None:
                self._anki_decks_loaded = True
                self.update_decks(decks)
            self.set_anki_status(True, version=ver)
            if fetch_decks or not was_connected:
                self.check_duplicate_async()

        def _err(exc: Exception) -> None:
            self._anki_poll_in_flight = False
            if self._destroyed:
                return
            self.set_anki_status(False, detail=str(exc))

        def _discard() -> None:
            self._anki_poll_in_flight = False

        try:
            self._tasks.submit(_work, _ok, _err, key="anki_status", on_discard=_discard)
        except Exception:
            self._anki_poll_in_flight = False
            raise

    def _schedule_duplicate_check(self) -> None:
        if self._dup_timeout_id is not None:
            GLib.source_remove(self._dup_timeout_id)
            self._dup_timeout_id = None
        self._duplicate_note_ids = []
        self._duplicate_allow_auto = False
        expr = self.expression_entry.get_text().strip()
        if not expr or self.services.anki is None:
            self.dup_badge.set_visible(False)
            return

        def _fire() -> bool:
            self._dup_timeout_id = None
            self.check_duplicate_async(expr)
            return False

        self._dup_timeout_id = GLib.timeout_add(350, _fire)

    def check_duplicate_async(self, expression: str | None = None) -> None:
        from hiroba.anki.client import classify_duplicate_notes

        expr = (expression if expression is not None else self.expression_entry.get_text()).strip()
        anki = self.services.anki
        if not expr or anki is None:
            self._duplicate_note_ids = []
            self._duplicate_allow_auto = False
            self.dup_badge.set_visible(False)
            return

        deck = self.get_selected_deck()
        model = self._active_model_name()
        cur_pos = self.pos_entry.get_text().strip() if self._language_mode == "en" else ""
        cur_reading = self.reading_entry.get_text().strip() if self._language_mode == "ja" else ""

        def _work() -> dict[str, Any]:
            note_ids = anki.find_duplicates(expr, deck_name=deck, model_name=model)
            if not note_ids:
                return classify_duplicate_notes([], None)
            infos = None
            if hasattr(anki, "notes_info"):
                try:
                    infos = anki.notes_info(note_ids)
                except Exception:
                    infos = None
            return classify_duplicate_notes(
                note_ids,
                infos,
                current_pos=cur_pos,
                current_reading=cur_reading,
            )

        def _done(result: dict[str, Any]) -> None:
            if self.expression_entry.get_text().strip() != expr:
                return
            conflict_ids = list(result.get("conflict_ids") or [])
            allow_auto = bool(result.get("allow_auto_duplicate"))
            self._duplicate_note_ids = conflict_ids
            self._duplicate_allow_auto = allow_auto

            if conflict_ids:
                self.dup_badge.remove_css_class("pill-freq")
                self.dup_badge.add_css_class("pill-dup")
                self.dup_badge.set_text(f"⚠ 已存在 ({len(conflict_ids)})")
                self.dup_badge.set_tooltip_text(
                    f"Anki 中已找到 {len(conflict_ids)} 张相同词条卡片（提交时将提示是否强制重复添加）"
                )
                self.dup_badge.set_visible(True)
            elif allow_auto:
                self.dup_badge.remove_css_class("pill-dup")
                self.dup_badge.add_css_class("pill-freq")
                other_pos = result.get("other_pos") or []
                other_readings = result.get("other_readings") or []
                if other_pos:
                    desc = " / ".join(other_pos[:3])
                    self.dup_badge.set_text(f"ℹ 已有异词性 ({desc})")
                    self.dup_badge.set_tooltip_text(
                        f"Anki 中已有「{expr}」的其他词性卡片（{desc}），当前词性不冲突，提交时将自动放行添加"
                    )
                elif other_readings:
                    desc = " / ".join(other_readings[:3])
                    self.dup_badge.set_text(f"ℹ 已有异读 ({desc})")
                    self.dup_badge.set_tooltip_text(
                        f"Anki 中已有「{expr}」的其他读音卡片（{desc}），当前读音不冲突，提交时将自动放行添加"
                    )
                else:
                    self.dup_badge.set_text("ℹ 同形不同义（可添加）")
                    self.dup_badge.set_tooltip_text("当前卡片与已有词条不冲突，提交时将自动放行添加")
                self.dup_badge.set_visible(True)
            else:
                self.dup_badge.set_visible(False)

        def _err(_e: Exception) -> None:
            self._duplicate_note_ids = []
            self._duplicate_allow_auto = False
            self.dup_badge.set_visible(False)

        self._tasks.submit(_work, _done, _err, key="dup")

    def build_note_draft(self) -> LapisNoteDraft:
        """Build a LapisNoteDraft (Japanese Lapis or Hiroba English) from current widget values."""
        expr = self.expression_entry.get_text().strip()
        reading = self.reading_entry.get_text().strip()
        furigana = "" if self._language_mode == "en" else self.furigana_entry.get_text().strip()
        if self._language_mode == "ja" and not furigana and expr:
            furigana = safe_build_furigana(expr, reading)

        tags = [t for t in self.tags_entry.get_text().split() if t]
        picture_path = (
            self._picture_path
            if (self._picture_path and self.picture_attach_check.get_active())
            else None
        )

        return LapisNoteDraft(
            deck_name=self.get_selected_deck(),
            model_name=self._active_model_name(),
            expression=expr,
            expression_furigana=furigana,
            expression_reading=reading,
            main_definition=_get_text(self.main_def_view).strip(),
            sentence=_get_text(self.sentence_view).strip(),
            sentence_furigana="" if self._language_mode == "en" else self.sentence_furigana_entry.get_text().strip(),
            glossary=_get_text(self.glossary_view).strip(),
            hint=self.hint_entry.get_text().strip(),
            card_type=self.get_card_type(),
            pitch_position="" if self._language_mode == "en" else self._pitch_position_html,
            pitch_categories="" if self._language_mode == "en" else self._pitch_categories,
            frequency=self._frequency_html,
            freq_sort=self._freq_sort,
            misc_info=self.misc_info_entry.get_text().strip(),
            tags=tags,
            language=self._language_mode,
            part_of_speech=self.pos_entry.get_text().strip() if self._language_mode == "en" else "",
            sentence_translation=(
                self.sentence_translation_entry.get_text().strip()
                if self._language_mode == "en"
                else ""
            ),
            expression_audio_path=self._audio_path,
            picture_path=picture_path,
        )

    def trigger_add_to_anki(self, *, force_duplicate: bool = False) -> None:
        draft = self.build_note_draft()
        if not draft.expression and draft.sentence and draft.card_type == CardType.SENTENCE:
            draft.expression = strip_bold_tags(draft.sentence)
        if not draft.sentence and draft.expression and draft.card_type == CardType.SENTENCE:
            draft.sentence = draft.expression
        if not draft.expression:
            self.show_toast("请先填写单词或句子")
            self.focus_expression()
            return

        anki = self.services.anki
        if anki is None:
            self.show_toast("AnkiConnect 客户端未初始化")
            return

        if not force_duplicate and self._duplicate_note_ids:
            self._prompt_force_duplicate(draft, count=len(self._duplicate_note_ids))
            return

        effective_allow_dup = bool(force_duplicate or self._duplicate_allow_auto)
        self._submit_draft_to_anki(draft, allow_duplicate=effective_allow_dup)

    def _capture_pending_audio_context(self, draft: LapisNoteDraft) -> dict[str, Any]:
        """Snapshot audio-fetch state before submission clears the form."""
        expr = (draft.expression or "").strip()
        reading = (draft.expression_reading or "").strip()
        inflight = self._inflight_audio_fetch
        if inflight is not None:
            same_lang = inflight.language == draft.language
            same_target = (
                (bool(expr) and inflight.expr == expr)
                or (not expr and bool(reading) and inflight.reading == reading)
            )
            if not (same_lang and same_target):
                inflight = None

        req_source = (
            self._current_audio_source
            if self._audio_source_overridden
            else (self.config.audio_source or "auto").strip().lower()
        )
        entries_snapshot = (
            list(self._last_lookup.exact_entries)
            if (
                self._last_lookup is not None
                and self._last_lookup.exact_entries
                and expr
                and (self._last_lookup.query or "").strip().lower() == expr.lower()
            )
            else None
        )
        return {
            "inflight": inflight,
            "cleared_by_user": bool(self._audio_cleared_by_user),
            "req_source": req_source,
            "source_overridden": bool(self._audio_source_overridden),
            "entries": entries_snapshot,
            "preferred_accent": (
                getattr(self.config, "english_accent", "us") if draft.language == "en" else ""
            ),
        }

    def _current_form_fingerprint(self) -> tuple[str, ...]:
        """Snapshot of editable text fields used to distinguish post-add state from active editing."""
        return (
            self.expression_entry.get_text(),
            self.reading_entry.get_text(),
            self.furigana_entry.get_text(),
            self.pitch_entry.get_text(),
            self.pos_entry.get_text(),
            _get_text(self.main_def_view),
            _get_text(self.sentence_view),
            self.sentence_furigana_entry.get_text(),
            self.sentence_translation_entry.get_text(),
            _get_text(self.glossary_view),
            self.hint_entry.get_text(),
            self.misc_info_entry.get_text(),
        )

    def _is_form_empty(self) -> bool:
        return not any(part.strip() for part in self._current_form_fingerprint())

    def _is_text_input_focused(self) -> bool:
        focus = self.get_focus()
        if focus is None:
            return False
        return isinstance(focus, (Gtk.Editable, Gtk.TextView))

    def _sync_undo_button(self) -> None:
        if not hasattr(self, "undo_btn"):
            return
        undo_hint = format_accel_human(getattr(self.config, "shortcut_undo_add", "<Control>z"))
        hint_suffix = f" ({undo_hint})" if undo_hint != "未设置" else ""
        if self._anki_undo_stack:
            latest = self._anki_undo_stack[-1]
            expr_label = latest.display_expr or f"#{latest.note_id}"
            self.undo_btn.set_tooltip_text(
                f"撤销刚添加的「{expr_label}」(#{latest.note_id}){hint_suffix}"
            )
            self.undo_btn.set_visible(True)
            self.undo_btn.set_sensitive(not self._undo_in_flight)
        else:
            self.undo_btn.set_tooltip_text(f"撤销刚添加到 Anki 的卡片{hint_suffix}")
            self.undo_btn.set_visible(False)

    def _snapshot_form_for_undo(self, draft: LapisNoteDraft) -> _AddedNoteUndoEntry:
        """Capture the full UI form state before submission clears or resets fields."""
        return _AddedNoteUndoEntry(
            note_id=0,
            display_expr=(draft.expression or self.expression_entry.get_text()).strip(),
            expression=self.expression_entry.get_text(),
            reading=self.reading_entry.get_text(),
            furigana=self.furigana_entry.get_text(),
            furigana_manual=bool(self._furigana_manual),
            pitch_text=self.pitch_entry.get_text(),
            pitch_position_html=self._pitch_position_html,
            pitch_categories=self._pitch_categories,
            pitch_is_verb_or_adj=bool(self._pitch_is_verb_or_adj),
            pitch_badge_text=self.pitch_badge.get_text(),
            pitch_badge_tooltip=self.pitch_badge.get_tooltip_text() or "",
            pitch_badge_visible=bool(self.pitch_badge.get_visible()),
            frequency_html=self._frequency_html,
            freq_sort=self._freq_sort,
            freq_badge_text=self.freq_badge.get_text(),
            freq_badge_tooltip=self.freq_badge.get_tooltip_text() or "",
            freq_badge_visible=bool(self.freq_badge.get_visible()),
            pos=self.pos_entry.get_text(),
            main_definition=_get_text(self.main_def_view),
            sentence=_get_text(self.sentence_view),
            sentence_furigana=self.sentence_furigana_entry.get_text(),
            sentence_translation=self.sentence_translation_entry.get_text(),
            glossary=_get_text(self.glossary_view),
            hint=self.hint_entry.get_text(),
            misc_info=self.misc_info_entry.get_text(),
            tags_text=self.tags_entry.get_text(),
            card_type=self.get_card_type(),
            deck_name=self.get_selected_deck(),
            language_mode=self._language_mode,
            audio_path=draft.expression_audio_path or self._audio_path,
            audio_attached_source=self._audio_attached_source,
            audio_attached_expr=self._audio_attached_expr,
            audio_attached_reading=self._audio_attached_reading,
            recorded_audio_path=self._recorded_audio_path,
            current_audio_source=self._current_audio_source,
            audio_source_overridden=bool(self._audio_source_overridden),
            audio_cleared_by_user=bool(self._audio_cleared_by_user),
            picture_path=self._picture_path,
            picture_attach_active=bool(self.picture_attach_check.get_active()),
            picture_info_text=self.picture_info_label.get_text(),
            selected_token_range=self._selected_token_range,
        )

    def _restore_undo_entry(self, entry: _AddedNoteUndoEntry) -> None:
        """Restore the UI form state captured in ``entry`` after deleting the Anki note."""
        self._tasks.invalidate("lookup")
        self._tasks.invalidate("llm")
        self._tasks.invalidate("audio")
        self._tasks.invalidate("dup")
        if self._dup_timeout_id is not None:
            GLib.source_remove(self._dup_timeout_id)
            self._dup_timeout_id = None
        if self._sentence_token_timeout_id is not None:
            GLib.source_remove(self._sentence_token_timeout_id)
            self._sentence_token_timeout_id = None

        self._post_add_form_fingerprint = None
        self._last_lookup = None
        self._sense_pick_buttons.clear()
        self._duplicate_note_ids = []
        self._duplicate_allow_auto = False
        self.dup_badge.set_visible(False)
        self.lookup_revealer.set_reveal_child(False)
        self._inflight_audio_fetch = None

        self.set_language_mode(entry.language_mode, sync_deck=False)
        self.expression_entry.set_text(entry.expression)
        if self._language_mode != entry.language_mode:
            self.set_language_mode(entry.language_mode, sync_deck=False)
        self.set_selected_deck(entry.deck_name)
        self.set_card_type(entry.card_type)

        self._set_reading_programmatic(entry.reading, auto=False)
        self._set_furigana_programmatic(entry.furigana, manual=entry.furigana_manual)

        self._pitch_position_html = entry.pitch_position_html
        self._pitch_categories = entry.pitch_categories
        self._pitch_is_verb_or_adj = entry.pitch_is_verb_or_adj
        self._updating_pitch = True
        try:
            self.pitch_entry.set_text(entry.pitch_text)
        finally:
            self._updating_pitch = False
        self.pitch_badge.set_text(entry.pitch_badge_text)
        self.pitch_badge.set_tooltip_text(entry.pitch_badge_tooltip or None)
        self.pitch_badge.set_visible(entry.pitch_badge_visible and entry.language_mode != "en")

        self._frequency_html = entry.frequency_html
        self._freq_sort = entry.freq_sort
        self.freq_badge.set_text(entry.freq_badge_text)
        self.freq_badge.set_tooltip_text(entry.freq_badge_tooltip or None)
        self.freq_badge.set_visible(entry.freq_badge_visible)

        self.pos_entry.set_text(entry.pos)
        _set_text(self.main_def_view, entry.main_definition)

        self._set_sentence_programmatic(entry.sentence)
        if entry.sentence.strip():
            self.refresh_sentence_tokens(entry.sentence)
            if entry.selected_token_range is not None:
                lo, hi = entry.selected_token_range
                if 0 <= lo <= hi < len(self._sentence_tokens):
                    self._set_active_token_range((lo, hi))
        else:
            self._clear_sentence_tokens()

        self.sentence_furigana_entry.set_text(entry.sentence_furigana)
        self.sentence_translation_entry.set_text(entry.sentence_translation)
        _set_text(self.glossary_view, entry.glossary)
        self.hint_entry.set_text(entry.hint)
        self.misc_info_entry.set_text(entry.misc_info)
        self.tags_entry.set_text(entry.tags_text)

        self._recorded_audio_path = entry.recorded_audio_path
        self._current_audio_source = entry.current_audio_source or self._default_concrete_audio_source()
        self._audio_source_overridden = entry.audio_source_overridden
        if entry.audio_path and Path(entry.audio_path).is_file():
            self.set_audio_attachment(entry.audio_path)
            self._audio_attached_source = entry.audio_attached_source
            self._audio_attached_expr = entry.audio_attached_expr
            self._audio_attached_reading = entry.audio_attached_reading
        else:
            self.set_audio_attachment(None)
        self._audio_cleared_by_user = entry.audio_cleared_by_user
        self._sync_audio_source_button()

        if entry.picture_path:
            self.set_picture_attachment(entry.picture_path, detail=entry.picture_info_text)
            self.picture_attach_check.set_active(entry.picture_attach_active)
        else:
            self.set_picture_attachment(None)

        self._schedule_duplicate_check()
        self.focus_expression()

    def _on_undo_shortcut_activated(self, *, is_ctrl_z: bool = True) -> bool:
        """Handle the undo-add shortcut, deferring Ctrl+Z to GTK text widgets during text editing."""
        if not self._anki_undo_stack:
            if is_ctrl_z and self._is_text_input_focused():
                return False
            self.show_toast("没有可撤销的 Anki 制卡记录")
            return True

        if is_ctrl_z and self._is_text_input_focused():
            untouched_after_add = (
                self._post_add_form_fingerprint is not None
                and self._current_form_fingerprint() == self._post_add_form_fingerprint
            )
            if not (untouched_after_add or self._is_form_empty()):
                return False

        self.trigger_undo_last_add()
        return True

    def trigger_undo_last_add(self, *, expected_note_id: int | None = None) -> bool:
        """Delete the most recently added Anki note (or ``expected_note_id``) and restore its form."""
        if self._undo_in_flight:
            return False

        if not self._anki_undo_stack:
            if expected_note_id is None:
                self.show_toast("没有可撤销的 Anki 制卡记录")
            return False

        anki = self.services.anki
        if anki is None:
            self.show_toast("AnkiConnect 客户端未初始化")
            return False
        if not hasattr(anki, "delete_notes"):
            self.show_toast("当前 Anki 客户端不支持撤销删除")
            return False

        pop_index: int | None = None
        if expected_note_id is None:
            pop_index = len(self._anki_undo_stack) - 1
        else:
            for idx in range(len(self._anki_undo_stack) - 1, -1, -1):
                if self._anki_undo_stack[idx].note_id == expected_note_id:
                    pop_index = idx
                    break
            if pop_index is None:
                return False

        entry = self._anki_undo_stack.pop(pop_index)
        note_id = entry.note_id
        self._undone_note_ids.add(note_id)
        self._tasks.invalidate(f"post_add_audio:{note_id}")
        self._tasks.invalidate(f"post_add_pitch:{note_id}")
        self._tasks.invalidate(f"post_add_tr:{note_id}")

        self._undo_in_flight = True
        self._sync_undo_button()
        self._set_busy(True, f"正在撤销 #{note_id}...")

        def _work() -> None:
            anki.delete_notes([note_id])

        def _ok(_res: Any) -> None:
            self._undo_in_flight = False
            self._restore_undo_entry(entry)
            self._sync_undo_button()
            label = f"「{entry.display_expr}」" if entry.display_expr else ""
            self._set_busy(False, f"已撤销添加 {label} (#{note_id})".strip())
            self.show_toast(f"↩ 已从 Anki 撤销{label} (#{note_id})，已恢复表单")

        def _err(exc: Exception) -> None:
            self._undo_in_flight = False
            self._undone_note_ids.discard(note_id)
            insert_at = min(pop_index, len(self._anki_undo_stack))
            self._anki_undo_stack.insert(insert_at, entry)
            self._sync_undo_button()
            msg = str(exc)
            low_msg = msg.lower()
            if any(k in low_msg for k in ("failed to connect", "connection refused", "timed out")):
                self.set_anki_status(False, detail=msg)
            self._set_busy(False, "撤销失败")
            self.show_toast(f"撤销失败: {msg}", timeout=5)

        def _discard() -> None:
            self._undo_in_flight = False
            self._sync_undo_button()
            self._set_busy(False)

        self._tasks.submit(_work, _ok, _err, key="undo_add_note", on_discard=_discard)
        return True

    def _submit_draft_to_anki(self, draft: LapisNoteDraft, *, allow_duplicate: bool = False) -> None:
        anki = self.services.anki
        if anki is None:
            self.show_toast("AnkiConnect 客户端未初始化")
            return

        # If audio finished loading while e.g. a duplicate dialog was open, attach it right away.
        if (
            not draft.expression_audio_path
            and not self._audio_cleared_by_user
            and self._audio_path
            and Path(self._audio_path).is_file()
            and (not self._audio_attached_expr or self._audio_attached_expr == draft.expression)
        ):
            draft.expression_audio_path = self._audio_path

        undo_snapshot = self._snapshot_form_for_undo(draft)
        pending_audio_ctx = self._capture_pending_audio_context(draft)

        self.add_btn.set_sensitive(False)
        self._set_busy(True, "正在添加到 Anki...")

        def _work() -> int:
            return anki.add_lapis_note(draft, allow_duplicate=allow_duplicate)

        def _ok(note_id: int) -> None:
            self.add_btn.set_sensitive(True)
            if not self._anki_connected:
                self.set_anki_status(True, version=self._anki_version)
            undo_snapshot.note_id = note_id
            self._undone_note_ids.discard(note_id)
            self._anki_undo_stack.append(undo_snapshot)
            if len(self._anki_undo_stack) > _MAX_ANKI_UNDO_HISTORY:
                del self._anki_undo_stack[:-_MAX_ANKI_UNDO_HISTORY]

            undo_hint = format_accel_human(getattr(self.config, "shortcut_undo_add", "<Control>z"))
            btn_lbl = f"撤销 ({undo_hint})" if undo_hint != "未设置" else "撤销"
            self._set_busy(False, f"已添加 #{note_id}")
            self.show_toast(
                f"✓ 已添加到 Anki (#{note_id})",
                timeout=5,
                button_label=btn_lbl,
                on_button_clicked=lambda nid=note_id: self.trigger_undo_last_add(
                    expected_note_id=nid
                ),
            )
            if self.keep_sentence_btn.get_active() and _get_text(self.sentence_view).strip():
                plain_sent = strip_bold_tags(_get_text(self.sentence_view))
                self._clear_word_fields()
                self._set_sentence_programmatic(plain_sent)
                self._sync_sentence_furigana(plain_sent)
                self._set_active_token_range(None)
                self.status_label.set_text(
                    f"已添加 #{note_id}（已保留例句，{undo_hint} 可撤销）"
                    if undo_hint != "未设置"
                    else f"已添加 #{note_id}（已保留例句，可继续点选下一个词）"
                )
            else:
                self.clear_fields()
                self.status_label.set_text(
                    f"已添加 #{note_id}（{undo_hint} 可撤销）"
                    if undo_hint != "未设置"
                    else f"已添加 #{note_id}"
                )
            self._post_add_form_fingerprint = self._current_form_fingerprint()
            self._sync_undo_button()
            self._maybe_post_add_audio(note_id, draft, pending_audio_ctx)
            self._maybe_post_add_llm_pitch(note_id, draft)
            self._maybe_post_add_llm_sentence_translation(note_id, draft)

        def _err(exc: Exception) -> None:
            self.add_btn.set_sensitive(True)
            msg = str(exc)
            if not allow_duplicate and "duplicate" in msg.lower():
                self._set_busy(False, "检测到重复词条")
                self._prompt_force_duplicate(draft, reason=msg)
                return
            low_msg = msg.lower()
            if any(k in low_msg for k in ("failed to connect", "connection refused", "timed out")):
                self.set_anki_status(False, detail=msg)
            self._set_busy(False, "添加失败")
            self.show_toast(f"添加失败: {msg}", timeout=5)

        def _discard() -> None:
            self.add_btn.set_sensitive(True)
            self._set_busy(False)

        self._tasks.submit(_work, _ok, _err, key="add_note", on_discard=_discard)

    def _maybe_post_add_audio(
        self,
        note_id: int,
        draft: LapisNoteDraft,
        ctx: dict[str, Any] | None = None,
    ) -> None:
        """Asynchronously wait for or fetch word audio and patch the newly added Anki note."""
        if draft.expression_audio_path or (draft.expression_audio or "").strip():
            return

        info = ctx or {}
        if info.get("cleared_by_user"):
            return

        inflight: _InFlightAudioFetch | None = info.get("inflight")
        req_source = str(info.get("req_source") or (self.config.audio_source or "auto")).strip().lower()
        source_overridden = bool(info.get("source_overridden", False))
        if req_source == "local":
            return

        expr = (draft.expression or "").strip()
        reading = (draft.expression_reading or "").strip()
        if not expr and not reading:
            return

        # Skip pure sentence cards unless an explicit audio fetch was already running for it
        if inflight is None and (
            draft.card_type == CardType.SENTENCE or (expr and self._is_sentence_text(expr))
        ):
            return

        auto_disabled = not is_word_audio_enabled(
            self.config,
            language=draft.language,
            has_local_db=self.services.db is not None,
        )
        if auto_disabled and inflight is None and not source_overridden:
            return

        anki = self.services.anki
        if anki is None:
            return
        if not hasattr(anki, "store_media_file_from_path") or not hasattr(anki, "update_note_fields"):
            return

        audio_service = self.services.audio
        db = self.services.db
        lookup_engine = self.services.lookup_engine
        if inflight is None and audio_service is None and db is None:
            return

        entries_snapshot = info.get("entries")
        pref_accent = str(info.get("preferred_accent") or "")
        try_mdx = bool(expr) and (req_source == "mdx" or not source_overridden)

        def _work() -> tuple[str, str, str] | None:
            if note_id in self._undone_note_ids:
                return None
            audio_path: Path | None = None
            actual_source = ""
            if inflight is not None and inflight.path is not None and Path(inflight.path).is_file():
                audio_path = Path(inflight.path)
                actual_source = inflight.actual_source

            if audio_path is None:
                resolved, src, _eff_r = resolve_word_audio_file(
                    expr,
                    reading=reading,
                    language=draft.language,
                    source=req_source if req_source != "none" else "auto",
                    try_mdx=try_mdx,
                    db=db,
                    lookup_engine=lookup_engine,
                    audio_service=audio_service,
                    entries=entries_snapshot,
                    preferred_accent=pref_accent,
                )
                if resolved is not None and Path(resolved).is_file():
                    audio_path = Path(resolved)
                    actual_source = src

            if audio_path is None or note_id in self._undone_note_ids:
                return None

            attached = attach_audio_to_anki_note(
                anki,
                note_id,
                audio_path,
                model_name=draft.model_name,
                language=draft.language,
            )
            if attached is None:
                return None
            audio_field, stored = attached
            return audio_field, stored, actual_source

        def _ok(res: tuple[str, str, str] | None) -> None:
            if not res or note_id in self._undone_note_ids:
                return
            audio_field, stored, actual_source = res
            logger.info(
                "[音频补充] 已为卡片 #%d (%s) 回写音频: %s=[sound:%s] (%s)",
                note_id,
                expr or reading,
                audio_field,
                stored,
                actual_source or "audio",
            )
            if not self._destroyed:
                self.show_toast(f"✓ 已为「{expr or reading}」自动补充发音")

        def _err(exc: Exception) -> None:
            if note_id in self._undone_note_ids:
                return
            logger.warning("[音频补充] 卡片 #%d (%s) 音频获取或回写失败: %s", note_id, expr or reading, exc)

        task_key = f"post_add_audio:{note_id}"
        if inflight is not None:
            def _on_inflight_done(_inf: _InFlightAudioFetch) -> None:
                if self._destroyed or note_id in self._undone_note_ids:
                    return
                self._tasks.submit(_work, _ok, _err, key=task_key)

            inflight.add_done_callback(_on_inflight_done)
        else:
            self._tasks.submit(_work, _ok, _err, key=task_key)

    def _is_llm_configured(self) -> bool:
        from hiroba.services.card_builder import is_llm_configured

        return is_llm_configured(self.config)

    def _maybe_post_add_llm_pitch(self, note_id: int, draft: LapisNoteDraft) -> None:
        """Asynchronously analyze Japanese word pitch via LLM and patch the newly added Anki note."""
        if not getattr(self.config, "llm_auto_pitch_after_add", False):
            return
        if draft.language != "ja" or draft.card_type == CardType.SENTENCE:
            return
        expr = (draft.expression or "").strip()
        if not expr or self._is_sentence_text(expr) or (draft.pitch_position or "").strip():
            return

        llm = self.services.llm
        anki = self.services.anki
        if (
            llm is None
            or anki is None
            or not hasattr(llm, "analyze_pitch")
            or not hasattr(anki, "update_note_fields")
            or not self._is_llm_configured()
        ):
            return

        from hiroba.services.enrichment import enrich_note_pitch

        def _work() -> tuple[str, str] | None:
            if note_id in self._undone_note_ids:
                return None
            pitch_html, pitch_cat = enrich_note_pitch(
                note_id=note_id,
                draft=draft,
                llm=llm,
                anki=anki,
            )
            return (pitch_html, pitch_cat) if pitch_html else None

        def _ok(res: tuple[str, str] | None) -> None:
            if not res or note_id in self._undone_note_ids:
                return
            pitch_html, pitch_cat = res
            logger.info(
                "[声调补充] 已为卡片 #%d (%s) 回写声调: PitchPosition=%s, PitchCategories=%s",
                note_id,
                expr,
                pitch_html,
                pitch_cat,
            )
            self.show_toast(f"✓ 已为「{expr}」自动补充声调")

        def _err(exc: Exception) -> None:
            if note_id in self._undone_note_ids:
                return
            logger.warning("[声调补充] 卡片 #%d (%s) 声调分析或回写失败: %s", note_id, expr, exc)

        self._tasks.submit(_work, _ok, _err, key=f"post_add_pitch:{note_id}")

    def _maybe_post_add_llm_sentence_translation(self, note_id: int, draft: LapisNoteDraft) -> None:
        """Asynchronously translate a whole-sentence card (no target word selected) and patch Anki."""
        if not should_auto_translate_sentence(draft, self.config):
            return

        llm = self.services.llm
        anki = self.services.anki
        if (
            llm is None
            or anki is None
            or not hasattr(llm, "translate_sentence")
            or not hasattr(anki, "update_note_fields")
            or not self._is_llm_configured()
        ):
            return

        from hiroba.services.enrichment import enrich_note_sentence_translation

        target_lang = (self.config.llm_target_lang or "简体中文").strip()

        def _work() -> str | None:
            if note_id in self._undone_note_ids:
                return None
            tr = enrich_note_sentence_translation(
                note_id=note_id,
                draft=draft,
                llm=llm,
                anki=anki,
                target_lang=target_lang,
            )
            return tr or None

        def _ok(tr: str | None) -> None:
            if not tr or note_id in self._undone_note_ids:
                return
            logger.info("[整句翻译] 已为卡片 #%d 回写翻译: %s", note_id, tr)
            preview = tr[:24] + ("…" if len(tr) > 24 else "")
            self.show_toast(f"✓ 已为整句卡自动补充翻译: {preview}")

        def _err(exc: Exception) -> None:
            if note_id in self._undone_note_ids:
                return
            logger.warning("[整句翻译] 卡片 #%d 翻译或回写失败: %s", note_id, exc)

        self._tasks.submit(_work, _ok, _err, key=f"post_add_tr:{note_id}")

    def _prompt_force_duplicate(
        self,
        draft: LapisNoteDraft,
        *,
        count: int = 0,
        reason: str = "",
    ) -> None:
        dialog = Adw.AlertDialog()
        dialog.set_heading("是否强制重复添加？")
        if count > 0:
            body = f"牌组「{draft.deck_name}」中已存在 {count} 张词条为「{draft.expression}」的卡片。"
        elif reason:
            body = f"Anki 提示该词条已存在（{reason}）。是否仍然强制添加？"
        else:
            body = f"牌组「{draft.deck_name}」中已存在相同词条「{draft.expression}」。是否强制重复添加？"
        dialog.set_body(body)
        dialog.add_response("cancel", "取消")
        dialog.add_response("force", "强制重复添加")
        dialog.set_response_appearance("force", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def _on_response(_dlg: Adw.AlertDialog, response: str) -> None:
            self._last_dup_dialog = None
            if response == "force":
                self._submit_draft_to_anki(draft, allow_duplicate=True)

        dialog.connect("response", _on_response)
        self._last_dup_dialog = dialog
        dialog.present(self)
