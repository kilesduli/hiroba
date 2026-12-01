"""AnkiConnect status polling, duplicate checks, card drafting, submission, and post-add enrichment."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango

from hiroba.hotkeys import format_accel_human
from hiroba.models import (
    CapturePayload,
    CardType,
    LLMAnalysisResult,
    LapisNoteDraft,
    LookupResult,
    OCRResult,
    PitchAccentEntry,
    SentenceToken,
    apply_bold_span,
    strip_bold_tags,
)
from hiroba.services.enrichment import (
    attach_audio_to_anki_note,
    resolve_word_audio_file,
)
from hiroba.ui.main.helpers import (
    CARD_TYPE_ITEMS,
    QUICK_AUDIO_SOURCES,
    _CONCRETE_AUDIO_SOURCE_IDS,
    _InFlightAudioFetch,
    _get_text,
    _set_text,
)
from hiroba.ui.services import (
    extract_local_mdx_audio,
    safe_build_furigana,
    safe_format_frequency_fields,
    safe_format_glossary_html,
    safe_format_pitch_fields,
    safe_parse_pitch_hint,
    summarize_compound_result,
    summarize_entry_text,
)

logger = logging.getLogger(__name__)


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

        try:
            self.services.run_async(_work, _ok, _err)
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

        pending_audio_ctx = self._capture_pending_audio_context(draft)

        self.add_btn.set_sensitive(False)
        self._set_busy(True, "正在添加到 Anki...")

        def _work() -> int:
            return anki.add_lapis_note(draft, allow_duplicate=allow_duplicate)

        def _ok(note_id: int) -> None:
            self.add_btn.set_sensitive(True)
            if not self._anki_connected:
                self.set_anki_status(True, version=self._anki_version)
            self._set_busy(False, f"已添加 #{note_id}")
            self.show_toast(f"✓ 已添加到 Anki (#{note_id})")
            if self.keep_sentence_btn.get_active() and _get_text(self.sentence_view).strip():
                plain_sent = strip_bold_tags(_get_text(self.sentence_view))
                self._clear_word_fields()
                self._set_sentence_programmatic(plain_sent)
                self._sync_sentence_furigana(plain_sent)
                self._set_active_token_range(None)
                self.status_label.set_text(f"已添加 #{note_id}（已保留例句，可继续点选下一个词）")
            else:
                self.clear_fields()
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

        self.services.run_async(_work, _ok, _err)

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

        cfg_source = (self.config.audio_source or "auto").strip().lower()
        auto_disabled = (cfg_source == "none") or (
            cfg_source == "auto" and not getattr(self.config, "audio_enabled_sources", ["jpod101"])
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
            audio_path: Path | None = None
            actual_source = ""
            if inflight is not None:
                inflight.done.wait(timeout=30.0)
                if inflight.path is not None and Path(inflight.path).is_file():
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

            if audio_path is None:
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
            if not res:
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
            logger.warning("[音频补充] 卡片 #%d (%s) 音频获取或回写失败: %s", note_id, expr or reading, exc)

        self._tasks.submit(_work, _ok, _err)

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
            pitch_html, pitch_cat = enrich_note_pitch(
                note_id=note_id,
                draft=draft,
                llm=llm,
                anki=anki,
            )
            return (pitch_html, pitch_cat) if pitch_html else None

        def _ok(res: tuple[str, str] | None) -> None:
            if not res:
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
            logger.warning("[声调补充] 卡片 #%d (%s) 声调分析或回写失败: %s", note_id, expr, exc)

        self._tasks.submit(_work, _ok, _err)

    def _maybe_post_add_llm_sentence_translation(self, note_id: int, draft: LapisNoteDraft) -> None:
        """Asynchronously translate a whole-sentence card (no target word selected) and patch Anki."""
        if not getattr(self.config, "llm_auto_translate_sentence_after_add", False):
            return
        if draft.card_type != CardType.SENTENCE:
            return

        raw_sent = (draft.sentence or "").strip()
        if not raw_sent or "<b>" in raw_sent.lower():
            return
        plain_sent = strip_bold_tags(raw_sent).strip()
        expr_plain = strip_bold_tags(draft.expression or "").strip()
        if expr_plain and expr_plain != plain_sent:
            return

        if draft.language == "en":
            if (draft.sentence_translation or "").strip() or (draft.main_definition or "").strip():
                return
        elif (draft.main_definition or "").strip():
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
            tr = enrich_note_sentence_translation(
                note_id=note_id,
                draft=draft,
                llm=llm,
                anki=anki,
                target_lang=target_lang,
            )
            return tr or None

        def _ok(tr: str | None) -> None:
            if not tr:
                return
            logger.info("[整句翻译] 已为卡片 #%d 回写翻译: %s", note_id, tr)
            preview = tr[:24] + ("…" if len(tr) > 24 else "")
            self.show_toast(f"✓ 已为整句卡自动补充翻译: {preview}")

        def _err(exc: Exception) -> None:
            logger.warning("[整句翻译] 卡片 #%d 翻译或回写失败: %s", note_id, exc)

        self._tasks.submit(_work, _ok, _err)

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
