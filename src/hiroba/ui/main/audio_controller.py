"""Audio source selector, local MDD/online fetch, playback, and microphone recording."""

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
from hiroba.services.enrichment import resolve_word_audio_file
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


class MainWindowAudioMixin:
    """Audio source selector, local MDD/online fetch, playback, and microphone recording."""

    def _on_clear_audio_clicked(self) -> None:
        """User explicitly removed the audio attachment via the badge close button."""
        self._audio_fetch_gen += 1
        self._inflight_audio_fetch = None
        self._audio_cleared_by_user = True
        self._tasks.invalidate("audio")
        self.set_audio_attachment(None)

    def set_audio_attachment(self, path: str | Path | None) -> None:
        if path is None:
            self._audio_path = None
            self._audio_attached_source = None
            self._audio_attached_expr = ""
            self._audio_attached_reading = ""
            self._last_audio_key = None
            self.audio_badge_box.set_visible(False)
            return
        self._audio_cleared_by_user = False
        p = Path(path)
        self._audio_path = str(p)
        self.audio_badge_label.set_text("♪ 已就绪")
        self.audio_badge_box.set_tooltip_text(p.name)
        self.audio_badge_box.set_visible(True)

    def _attached_audio_matches(self, expr: str, reading: str, target_source: str) -> bool:
        """Return True if the currently attached audio was already fetched for this card & source."""
        if not self._audio_path or not self._audio_attached_source:
            return False
        if not Path(self._audio_path).is_file():
            return False
        source_ok = (
            self._audio_attached_source == target_source
            or (
                target_source == "auto"
                and self._audio_attached_source in (self._current_audio_source, "mdx", "en_dict")
            )
            or (
                self._audio_attached_source == "mdx"
                and not self._audio_source_overridden
            )
        )
        if not source_ok:
            return False
        if self._audio_attached_expr != expr:
            return False
        if reading and self._audio_attached_reading and reading != self._audio_attached_reading:
            return False
        return True

    def _get_enabled_audio_sources(self) -> list[tuple[str, str, str]]:
        """Return enabled audio sources for the active language mode via the decoupled audio catalog."""
        from hiroba.audio.service import get_audio_sources_for_language

        lang = getattr(self, "_language_mode", "ja")
        return [
            (spec.id, spec.short_label, spec.label)
            for spec in get_audio_sources_for_language(lang, self.config)
        ]

    def _build_audio_source_popover(self) -> None:
        self._audio_source_popover = Gtk.Popover()
        self._audio_source_popover_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self._audio_source_popover_box.set_margin_top(4)
        self._audio_source_popover_box.set_margin_bottom(4)
        self._audio_source_popover_box.set_margin_start(4)
        self._audio_source_popover_box.set_margin_end(4)
        self._audio_source_popover.set_child(self._audio_source_popover_box)
        self.audio_source_btn.set_popover(self._audio_source_popover)
        self._audio_source_checks: dict[str, Gtk.Image] = {}
        self._sync_audio_source_button()

    def _default_concrete_audio_source(self) -> str:
        enabled_list = self._get_enabled_audio_sources()
        enabled_ids = {s[0] for s in enabled_list}
        cfg_src = (self.config.audio_source or "auto").strip().lower()
        if cfg_src in enabled_ids:
            return cfg_src
        if enabled_list:
            return enabled_list[0][0]
        return "none"

    def _sync_audio_source_button(self) -> None:
        from hiroba.audio.service import get_audio_source_spec

        enabled_list = self._get_enabled_audio_sources()
        enabled_ids = {s[0] for s in enabled_list}
        has_local = bool(self._recorded_audio_path) or self._current_audio_source == "local"

        # If current source is not valid for the active language/settings, fall back cleanly
        cur = self._current_audio_source
        if cur == "local":
            pass
        elif cur not in enabled_ids:
            if enabled_list:
                cur = enabled_list[0][0]
                self._current_audio_source = cur
                self._audio_source_overridden = False
            elif has_local:
                cur = "local"
                self._current_audio_source = "local"
            else:
                cur = "none"
                self._current_audio_source = "none"

        # Rebuild popover strictly with active-language enabled sources (+ local recording if present)
        self._clear_box(self._audio_source_popover_box)
        self._audio_source_checks.clear()

        for src_id, _short, full_desc in enabled_list:
            btn = Gtk.Button()
            btn.add_css_class("flat")
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            lbl = Gtk.Label(label=full_desc)
            lbl.set_xalign(0.0)
            lbl.set_hexpand(True)
            check = Gtk.Image.new_from_icon_name("object-select-symbolic")
            check.set_visible(src_id == cur)
            self._audio_source_checks[src_id] = check
            row.append(lbl)
            row.append(check)
            btn.set_child(row)
            btn.connect(
                "clicked",
                lambda *_, sid=src_id: (self._audio_source_popover.popdown(), self.set_audio_source(sid)),
            )
            self._audio_source_popover_box.append(btn)

        if has_local:
            local_btn = Gtk.Button()
            local_btn.add_css_class("flat")
            local_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            local_lbl = Gtk.Label(label="本地录音（麦克风录制）")
            local_lbl.set_xalign(0.0)
            local_lbl.set_hexpand(True)
            local_check = Gtk.Image.new_from_icon_name("object-select-symbolic")
            local_check.set_visible(cur == "local")
            self._audio_source_checks["local"] = local_check
            local_row.append(local_lbl)
            local_row.append(local_check)
            local_btn.set_child(local_row)
            local_btn.connect(
                "clicked",
                lambda *_: (self._audio_source_popover.popdown(), self.set_audio_source("local")),
            )
            self._audio_source_popover_box.append(local_btn)

        if not enabled_list and not has_local:
            empty_lbl = Gtk.Label(label="所有在线音源已在设置中关闭")
            empty_lbl.add_css_class("dim-label")
            empty_lbl.set_margin_top(4)
            empty_lbl.set_margin_bottom(4)
            empty_lbl.set_margin_start(6)
            empty_lbl.set_margin_end(6)
            self._audio_source_popover_box.append(empty_lbl)

        spec = get_audio_source_spec(cur, self._language_mode)
        short_lbl = spec.short_label if spec else "音源"
        full_desc = spec.label if spec else "选择音频来源"

        self.audio_source_btn.set_label(short_lbl)
        self.audio_source_btn.set_tooltip_text(f"当前音频来源：{full_desc}（点击切换其他音源）")

    def set_audio_source(self, source_id: str, fetch_and_play: bool = True) -> None:
        """Switch concrete audio source (or local recording) for the current card."""
        if source_id == "local":
            self._current_audio_source = "local"
            self._audio_source_overridden = True
            self._sync_audio_source_button()
            if self._recorded_audio_path and Path(self._recorded_audio_path).is_file():
                self.set_audio_attachment(self._recorded_audio_path)
                if fetch_and_play:
                    self.trigger_play_audio()
            return

        enabled_ids = {s[0] for s in self._get_enabled_audio_sources()}
        valid_ids = enabled_ids if self._language_mode == "en" else (enabled_ids | _CONCRETE_AUDIO_SOURCE_IDS)
        if source_id not in valid_ids:
            return
        self._current_audio_source = source_id
        self._audio_source_overridden = True
        self._sync_audio_source_button()
        expr = self.expression_entry.get_text().strip()
        reading = self.reading_entry.get_text().strip()
        if fetch_and_play and (expr or reading):
            if self._attached_audio_matches(expr, reading, source_id):
                self.trigger_play_audio()
                return
            self._last_audio_key = None
            self.trigger_fetch_audio(auto_triggered=False, source_override=source_id)

    def _maybe_auto_fetch_audio(
        self,
        reading_override: str | None = None,
        reset_source_order: bool = False,
    ) -> None:
        """Automatically request audio in background following configured source order."""
        if (self.config.audio_source or "auto") == "none":
            return
        if (self.config.audio_source or "auto") == "auto" and not getattr(
            self.config, "audio_enabled_sources", ["jpod101"]
        ):
            return
        if self.services.audio is None or self._recording_session is not None:
            return
        if self._current_audio_source == "local" and self._audio_path:
            return
        expr = self.expression_entry.get_text().strip()
        reading = (reading_override or self.reading_entry.get_text()).strip()
        if not expr and not reading:
            return
        if reset_source_order:
            self._audio_source_overridden = False
        req_source = (
            self._current_audio_source
            if self._audio_source_overridden
            else (self.config.audio_source or "auto")
        )
        if self._attached_audio_matches(expr, reading, req_source):
            return
        self.trigger_fetch_audio(auto_triggered=True, reading_override=reading)

    def _try_extract_local_mdx_audio(self, expr: str) -> Path | None:
        """Extract word pronunciation directly from sibling ``.mdd`` files (zero network calls)."""
        from hiroba.ui.services import extract_local_mdx_audio

        entries = None
        if (
            self._last_lookup is not None
            and self._last_lookup.exact_entries
            and (self._last_lookup.query or "").strip().lower() == expr.strip().lower()
        ):
            entries = list(self._last_lookup.exact_entries)
        pref_accent = (
            getattr(self.config, "english_accent", "us") if self._language_mode == "en" else ""
        )
        return extract_local_mdx_audio(
            self.services.db,
            self.services.lookup_engine,
            expr,
            entries=entries,
            preferred_accent=pref_accent,
        )

    def trigger_fetch_audio(
        self,
        auto_triggered: bool = False,
        source_override: str | None = None,
        reading_override: str | None = None,
    ) -> None:
        expr = self.expression_entry.get_text().strip()
        reading = (reading_override if reading_override is not None else self.reading_entry.get_text()).strip()
        if not reading and expr and self._last_lookup is not None and self._last_lookup.query == expr:
            reading = (self._last_lookup.suggested_reading or "").strip()
        if not expr and not reading:
            if not auto_triggered:
                self.show_toast("请先输入单词或读音")
            return
        audio = self.services.audio
        if audio is None:
            if not auto_triggered:
                self.show_toast("音频服务未就绪")
            return

        if source_override is not None:
            req_source = source_override
        elif self._current_audio_source == "local":
            if not auto_triggered:
                if self._audio_path and Path(self._audio_path).is_file():
                    self.trigger_play_audio()
                else:
                    self.show_toast("请先点击麦克风录制本地发音，或切换其他音源")
            return
        elif self._audio_source_overridden:
            req_source = self._current_audio_source
        else:
            req_source = (self.config.audio_source or "auto").strip().lower()
            if req_source == "none":
                if auto_triggered:
                    return
                # Manual click when settings disabled auto-fetch still uses the currently shown source
                req_source = self._current_audio_source

        # If the currently attached audio already came from this source for this word, play directly!
        effective_target = (
            source_override
            if source_override is not None
            else (self._current_audio_source if not auto_triggered else req_source)
        )
        if self._attached_audio_matches(expr, reading, effective_target):
            if not auto_triggered:
                logger.debug(
                    "[音频] 复用已拉取音频 (%s): %s -> 直接播放",
                    self._audio_attached_source,
                    Path(self._audio_path).name if self._audio_path else "",
                )
                self.trigger_play_audio()
            return

        if not auto_triggered:
            self._set_busy(True, "正在获取音频...")

        self._audio_cleared_by_user = False
        self._audio_fetch_gen += 1
        fetch_gen = self._audio_fetch_gen
        fetch_lang = self._language_mode
        try_mdx = bool(expr) and (
            req_source == "mdx"
            or (source_override is None and not self._audio_source_overridden)
        )
        entries_snapshot = (
            list(self._last_lookup.exact_entries)
            if (
                self._last_lookup is not None
                and self._last_lookup.exact_entries
                and (self._last_lookup.query or "").strip().lower() == expr.strip().lower()
            )
            else None
        )
        pref_accent = (
            getattr(self.config, "english_accent", "us") if fetch_lang == "en" else ""
        )
        online_req = "auto" if req_source == "mdx" else req_source
        fallback_source = (
            online_req
            if online_req in _CONCRETE_AUDIO_SOURCE_IDS
            else self._current_audio_source
        )
        inflight = _InFlightAudioFetch(
            gen=fetch_gen,
            expr=expr,
            reading=reading,
            language=fetch_lang,
            req_source=req_source,
        )
        self._inflight_audio_fetch = inflight

        def _work() -> tuple[Path, str, str]:
            try:
                p, actual, eff_reading = resolve_word_audio_file(
                    expr,
                    reading=reading,
                    language=fetch_lang,
                    source=req_source,
                    try_mdx=try_mdx,
                    db=self.services.db,
                    lookup_engine=self.services.lookup_engine,
                    audio_service=audio,
                    entries=entries_snapshot,
                    preferred_accent=pref_accent,
                )
                if p is None:
                    raise RuntimeError("未找到可用的音频源")
                actual_src = actual or fallback_source
                inflight.path = p
                inflight.actual_source = actual_src
                inflight.eff_reading = eff_reading
                return p, actual_src, eff_reading
            except Exception as exc:
                inflight.error = exc
                raise
            finally:
                inflight.done.set()

        def _ok(res: tuple[Path, str, str]) -> None:
            from hiroba.audio.service import get_audio_source_spec

            if self._inflight_audio_fetch is inflight:
                self._inflight_audio_fetch = None
            path, actual_source, eff_reading = res
            if not auto_triggered:
                self._set_busy(False)
            if fetch_gen != self._audio_fetch_gen or self._destroyed:
                return
            cur_expr = self.expression_entry.get_text().strip()
            if expr and cur_expr != expr:
                return
            enabled_ids = {s[0] for s in self._get_enabled_audio_sources()}
            if actual_source in enabled_ids or actual_source in _CONCRETE_AUDIO_SOURCE_IDS:
                self._current_audio_source = actual_source
                self._sync_audio_source_button()
            else:
                spec = get_audio_source_spec(actual_source, self._language_mode)
                if spec is not None:
                    self.audio_source_btn.set_label(spec.short_label)
                    self.audio_source_btn.set_tooltip_text(f"当前音频来源：{spec.label}")
            self._audio_attached_source = actual_source or self._current_audio_source
            self._audio_attached_expr = expr
            self._audio_attached_reading = eff_reading
            self._last_audio_key = (expr, eff_reading, self._current_audio_source)
            self.set_audio_attachment(path)
            if not auto_triggered:
                self.trigger_play_audio()
            elif self.config.audio_auto_play_on_fetch:
                self.trigger_play_audio()

        def _err(exc: Exception) -> None:
            if self._inflight_audio_fetch is inflight:
                self._inflight_audio_fetch = None
            if not auto_triggered:
                self._set_busy(False, "音频获取失败")
                if fetch_gen == self._audio_fetch_gen and not self._destroyed:
                    self.show_toast(f"音频获取失败: {exc}")

        def _discard() -> None:
            if self._inflight_audio_fetch is inflight:
                self._inflight_audio_fetch = None
            if not auto_triggered:
                self._set_busy(False)

        self._tasks.submit(
            _work,
            _ok,
            _err,
            key="audio",
            on_discard=_discard,
        )

    def trigger_play_audio(self) -> None:
        if not self._audio_path:
            return
        audio = self.services.audio
        if audio is None:
            return
        try:
            audio.play_audio(self._audio_path)
        except Exception as exc:  # noqa: BLE001
            self.show_toast(f"播放失败: {exc}")

    def _on_record_toggled(self, btn: Gtk.ToggleButton) -> None:
        audio = self.services.audio
        if audio is None:
            btn.set_active(False)
            self.show_toast("音频服务未就绪")
            return

        if btn.get_active():
            try:
                self._recording_session = audio.start_recording()
                self._current_audio_source = "local"
                self._audio_source_overridden = True
                self._sync_audio_source_button()
                btn.set_icon_name("media-playback-stop-symbolic")
                btn.add_css_class("recording-active")
                self.audio_badge_label.set_text("● 录音中")
                self.audio_badge_box.set_visible(True)
                self.status_label.set_text("正在录音，再次点击停止...")
            except Exception as exc:  # noqa: BLE001
                btn.set_active(False)
                self.show_toast(f"无法开始录音: {exc}")
        else:
            btn.set_icon_name("audio-input-microphone-symbolic")
            btn.remove_css_class("recording-active")
            session = self._recording_session
            self._recording_session = None
            if session is not None:
                try:
                    recorded_path = session.stop()
                    self._recorded_audio_path = str(recorded_path)
                    self._current_audio_source = "local"
                    self._audio_source_overridden = True
                    self.set_audio_attachment(recorded_path)
                    self._sync_audio_source_button()
                    self.status_label.set_text("录音完成")
                    self.show_toast("自定义发音已录制")
                except Exception as exc:  # noqa: BLE001
                    self.show_toast(f"停止录音失败: {exc}")
