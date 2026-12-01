"""Application wiring for Hiroba (GTK4 + Libadwaita)."""

from __future__ import annotations

import logging
import signal
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib

from hiroba.config import AppConfig
from hiroba.models import CapturePayload, CardType, LapisNoteDraft, LookupResult
from hiroba.ui.main_window import MainWindow, load_css
from hiroba.ui.services import (
    UIServices,
    safe_build_furigana,
    safe_format_frequency_fields,
    safe_format_glossary_html,
    safe_format_pitch_fields,
    summarize_compound_result,
    summarize_entry_text,
)

logger = logging.getLogger(__name__)


class HirobaApplication(Adw.Application):
    """Main Libadwaita application orchestrating services, bridge, and MainWindow."""

    def __init__(
        self,
        config: AppConfig | None = None,
        services: UIServices | None = None,
        application_id: str = "io.github.hiroba.App",
        start_minimized: bool = False,
        initial_action: str | None = None,
    ) -> None:
        super().__init__(
            application_id=application_id,
            flags=Gio.ApplicationFlags.DEFAULT_FLAGS,
        )
        self.config = config or (services.config if services is not None else AppConfig.load())
        self.services = services
        self.main_window: MainWindow | None = None
        self.tray: Any | None = None
        self._start_minimized = bool(start_minimized)
        self._initial_action = (initial_action or "").strip() or None
        self._initial_activate_done = False
        self._unix_signal_ids: list[int] = []
        self._holding = False
        self._force_quit = False
        self._bridge_host: str = self.config.bridge_host
        self._bridge_port: int = self.config.bridge_port
        self._bridge_enabled: bool = self.config.bridge_enabled

        self._register_app_actions()
        self._install_unix_signal_handlers()
        self.connect("activate", self._on_activate)
        self.connect("shutdown", self._on_shutdown)

    def _install_unix_signal_handlers(self) -> None:
        """Handle SIGINT (Ctrl-C) and SIGTERM cleanly inside the GLib main loop."""
        if not hasattr(GLib, "unix_signal_add"):
            return
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                sid = GLib.unix_signal_add(
                    GLib.PRIORITY_DEFAULT,
                    int(sig),
                    self._on_unix_signal,
                )
                self._unix_signal_ids.append(int(sid))
            except Exception:
                pass

    def _on_unix_signal(self) -> bool:
        logger.info("收到终止信号，正在退出 Hiroba")
        self.quit_app()
        return False

    def _register_app_actions(self) -> None:
        """Register Gio.SimpleActions callable remotely via D-Bus or global hotkeys."""
        action_names = (
            "toggle-window",
            "clipboard-text",
            "ocr-screenshot",
            "ocr-clipboard",
            "open-settings",
            "quit",
        )
        for name in action_names:
            act = Gio.SimpleAction.new(name, None)
            act.connect("activate", lambda _a, _p, n=name: self.trigger_action(n))
            self.add_action(act)

    def trigger_action(self, action_name: str) -> bool:
        """Execute a named global/remote action on the GTK main thread."""
        name = (action_name or "").strip().lower()
        if name == "toggle-window":
            self.toggle_window()
            return True
        if name == "clipboard-text":
            self.show_window()
            if self.main_window is not None:
                self.main_window.trigger_clipboard_text_capture()
            return True
        if name == "ocr-screenshot":
            self._tray_screenshot_ocr()
            return True
        if name == "ocr-clipboard":
            self._tray_clipboard_ocr()
            return True
        if name == "open-settings":
            self._tray_open_settings()
            return True
        if name == "quit":
            self.quit_app()
            return True
        return False

    # ------------------------------------------------------------------
    # Service Initialization & Reconfiguration
    # ------------------------------------------------------------------

    def _ensure_services(self) -> UIServices:
        if self.services is not None:
            if self.services.on_config_changed is None:
                self.services.on_config_changed = self._on_config_changed
            return self.services

        db = None
        lookup_engine = None
        try:
            from hiroba.yomitan import DictionaryDatabase, YomitanLookupEngine

            db = DictionaryDatabase(self.config.db_path)
            lookup_engine = YomitanLookupEngine(
                db,
                use_morphological=bool(self.config.use_morphological_tokenizer),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to initialize Yomitan engine: %s", exc)

        anki = self._build_anki_client()
        llm = self._build_llm_client()
        audio = self._build_audio_service()

        self.services = UIServices(
            config=self.config,
            db=db,
            lookup_engine=lookup_engine,
            anki=anki,
            llm=llm,
            audio=audio,
            bridge=None,
            on_config_changed=self._on_config_changed,
        )
        self._start_or_update_bridge()
        self._start_background_warmup()
        return self.services

    def _start_background_warmup(self) -> None:
        """Warm up enabled MDX keyword indexes & MeCab in the background so first lookup is instant."""
        if self.services is None:
            return
        db = self.services.db
        engine = self.services.lookup_engine
        if db is None and engine is None:
            return

        import threading
        import time

        def _warmup() -> None:
            t0 = time.monotonic()
            loaded = 0
            try:
                if db is not None and hasattr(db, "preload_mdx_readers"):
                    loaded = int(db.preload_mdx_readers())
                if engine is not None and hasattr(engine, "tokenizer"):
                    _ = engine.tokenizer
                logger.debug(
                    "[预热] 后台词典预加载完成 (MDX=%d, 耗时=%dms)",
                    loaded,
                    int((time.monotonic() - t0) * 1000),
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("[预热] 后台预加载跳过: %s", exc)

        threading.Thread(target=_warmup, name="hiroba-warmup", daemon=True).start()

    def _build_anki_client(self) -> Any | None:
        try:
            from hiroba.anki import AnkiConnectClient

            return AnkiConnectClient(
                url=self.config.ankiconnect_url,
                api_key=self.config.ankiconnect_api_key,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to initialize AnkiConnectClient: %s", exc)
            return None

    def _build_llm_client(self) -> Any | None:
        try:
            from hiroba.llm import LLMClient

            return LLMClient(self.config)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to initialize LLMClient: %s", exc)
            return None

    def _build_audio_service(self) -> Any | None:
        try:
            from hiroba.audio import AudioService

            return AudioService(self.config)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to initialize AudioService: %s", exc)
            return None

    def _start_or_update_bridge(self) -> None:
        if self.services is None:
            return
        old_bridge = self.services.bridge
        if old_bridge is not None:
            try:
                old_bridge.stop()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed stopping old bridge: %s", exc)
            self.services.bridge = None

        self._bridge_enabled = bool(self.config.bridge_enabled)
        self._bridge_host = self.config.bridge_host
        self._bridge_port = int(self.config.bridge_port)

        if not self._bridge_enabled:
            return

        try:
            from hiroba.bridge import BridgeServer

            bridge = BridgeServer(
                host=self._bridge_host,
                port=self._bridge_port,
                lookup_fn=self._bridge_lookup,
                lookup_prefix_fn=self._bridge_lookup_prefix,
                on_capture=self._bridge_on_capture,
                on_quick_add=self._bridge_on_quick_add,
                on_action=self._bridge_on_action,
            )
            bridge.start()
            self.services.bridge = bridge
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to start BridgeServer on %s:%s: %s", self._bridge_host, self._bridge_port, exc)

    def _on_config_changed(self, new_config: AppConfig) -> None:
        self.config = new_config
        if self.services is None:
            return
        self.services.config = new_config
        self.services.anki = self._build_anki_client()
        self.services.llm = self._build_llm_client()
        self.services.audio = self._build_audio_service()
        if self.services.lookup_engine is not None and hasattr(
            self.services.lookup_engine, "use_morphological"
        ):
            self.services.lookup_engine.use_morphological = bool(
                new_config.use_morphological_tokenizer
            )

        bridge_changed = (
            bool(new_config.bridge_enabled) != self._bridge_enabled
            or new_config.bridge_host != self._bridge_host
            or int(new_config.bridge_port) != self._bridge_port
        )
        if bridge_changed:
            self._start_or_update_bridge()
        self._sync_tray_and_hold()

    # ------------------------------------------------------------------
    # System Tray & Background Resident Mode
    # ------------------------------------------------------------------

    def _sync_tray_and_hold(self) -> None:
        want_tray = bool(self.config.enable_tray)
        if want_tray and self.tray is None:
            try:
                from hiroba.tray import StatusNotifierTray

                tray = StatusNotifierTray(
                    app_id="hiroba",
                    title="Hiroba",
                    tooltip="Hiroba · Anki Lapis 制卡（点击显示/隐藏）",
                    on_toggle=self.toggle_window,
                    on_clipboard_text=lambda: self.trigger_action("clipboard-text"),
                    on_screenshot_ocr=self._tray_screenshot_ocr,
                    on_clipboard_ocr=self._tray_clipboard_ocr,
                    on_settings=self._tray_open_settings,
                    on_quit=self.quit_app,
                )
                if tray.start():
                    self.tray = tray
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to start system tray: %s", exc)
        elif not want_tray and self.tray is not None:
            try:
                self.tray.stop()
            except Exception:
                pass
            self.tray = None

        want_hold = bool(self.config.minimize_to_tray)
        if want_hold and not self._holding:
            self.hold()
            self._holding = True
        elif not want_hold and self._holding:
            self.release()
            self._holding = False

    def toggle_window(self) -> None:
        if self.main_window is None:
            self._ensure_main_window()
        if self.main_window is None:
            return
        if self.main_window.get_visible():
            self.main_window.set_visible(False)
        else:
            self.main_window.set_visible(True)
            self.main_window.present()

    def show_window(self) -> None:
        if self.main_window is None:
            self._ensure_main_window()
        if self.main_window is not None:
            self.main_window.set_visible(True)
            self.main_window.present()

    def _tray_screenshot_ocr(self) -> None:
        self.show_window()
        if self.main_window is not None:
            self.main_window.trigger_screenshot_ocr()

    def _tray_clipboard_ocr(self) -> None:
        self.show_window()
        if self.main_window is not None:
            self.main_window.trigger_clipboard_ocr()

    def _tray_open_settings(self) -> None:
        self.show_window()
        if self.main_window is not None:
            self.main_window.open_settings()

    def quit_app(self) -> None:
        """Fully terminate Hiroba (bypassing minimize-to-tray)."""
        self._force_quit = True
        if self.tray is not None:
            try:
                self.tray.stop()
            except Exception:
                pass
            self.tray = None
        if self._holding:
            try:
                self.release()
            except Exception:
                pass
            self._holding = False
        if self.main_window is not None:
            self.main_window.close()
        self.quit()

    def _on_window_close_request(self, window: MainWindow) -> bool:
        if not self._force_quit and self.config.minimize_to_tray:
            window.set_visible(False)
            return True  # Prevent destruction; stay resident in tray
        return False

    def _ensure_main_window(self) -> MainWindow:
        load_css()
        services = self._ensure_services()
        if self.main_window is None:
            self.main_window = MainWindow(services=services, application=self)
            self.main_window.connect("close-request", self._on_window_close_request)
        return self.main_window

    # ------------------------------------------------------------------
    # Bridge Callbacks (called from HTTP server worker threads)
    # ------------------------------------------------------------------

    def _bridge_lookup(self, text: str) -> LookupResult:
        if self.services and self.services.lookup_engine is not None:
            return self.services.lookup_engine.lookup(text)
        return LookupResult(query=text)

    def _bridge_lookup_prefix(self, text: str, offset: int = 0) -> LookupResult:
        if self.services and self.services.lookup_engine is not None:
            return self.services.lookup_engine.lookup_sentence_prefix(text, offset)
        return LookupResult(query=text[offset:] if 0 < offset < len(text) else text)

    def _bridge_on_capture(self, payload: CapturePayload) -> None:
        GLib.idle_add(self._handle_capture_on_main_thread, payload)

    def _bridge_on_action(self, action_name: str) -> bool:
        valid = {"toggle-window", "clipboard-text", "ocr-screenshot", "ocr-clipboard", "open-settings", "quit"}
        name = (action_name or "").strip().lower()
        if name not in valid:
            return False
        GLib.idle_add(lambda n=name: (self.trigger_action(n), False)[1])
        return True

    def _handle_capture_on_main_thread(self, payload: CapturePayload) -> bool:
        if self.main_window is None:
            self._on_activate(self)
        if self.main_window is not None:
            self.main_window.apply_capture_payload(payload, auto_lookup=True)
            self.main_window.present()
        return False

    def _bridge_on_quick_add(self, payload: CapturePayload) -> dict[str, Any]:
        if self.services is None or self.services.anki is None:
            return {"ok": False, "error": "AnkiConnect 未初始化"}

        expr = (payload.expression or "").strip()
        if not expr:
            return {"ok": False, "error": "词条为空"}

        from hiroba.language import detect_language, extract_english_pos_from_entries

        reading = (payload.reading or "").strip()
        definition = (payload.definition or "").strip()
        glossary = ""
        pitch_pos = ""
        pitch_cat = ""
        freq_html = ""
        freq_sort = ""
        part_of_speech = ""
        exact_entries: list[Any] = []
        lang = (
            detect_language(expr or payload.sentence)
            if self.config.auto_detect_language
            else "ja"
        )

        if self.services.lookup_engine is not None:
            try:
                res = self.services.lookup_engine.lookup(expr)
                exact_entries = list(res.exact_entries or [])
                if not reading and res.suggested_reading:
                    reading = res.suggested_reading
                if not definition:
                    if res.exact_entries:
                        definition = summarize_entry_text(
                            res.exact_entries[0],
                            sentence=(payload.sentence or "").strip(),
                            use_external_tagger=bool(self.config.use_english_pos_tagger),
                        )
                    elif res.components:
                        definition = summarize_compound_result(res)
                if res.exact_entries:
                    glossary = safe_format_glossary_html(res.exact_entries)
                    if lang == "en":
                        part_of_speech = extract_english_pos_from_entries(
                            res.exact_entries,
                            word=expr,
                            sentence=(payload.sentence or "").strip(),
                            use_external_tagger=bool(self.config.use_english_pos_tagger),
                        )
                if lang == "ja":
                    pitch_pos, pitch_cat = safe_format_pitch_fields(res.pitches, reading)
                freq_html, freq_sort = safe_format_frequency_fields(res.frequencies)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Quick-add lookup failed for %s: %s", expr, exc)

        furigana = "" if lang == "en" else safe_build_furigana(expr, reading)
        req_ct = (payload.card_type or "").strip().lower()
        try:
            if req_ct:
                card_type = CardType(req_ct)
            elif payload.is_sentence:
                card_type = CardType.SENTENCE
            else:
                card_type = CardType(self.config.default_card_type)
        except ValueError:
            card_type = CardType.VOCAB

        target_deck = (
            (self.config.english_deck or "english")
            if lang == "en"
            else (self.config.default_deck or "japanese")
        )
        target_model = (
            (self.config.english_model or "Hiroba English")
            if lang == "en"
            else (self.config.default_model or "Lapis")
        )
        misc_parts = [p for p in (payload.title.strip(), payload.url.strip()) if p]
        draft = LapisNoteDraft(
            deck_name=target_deck,
            model_name=target_model,
            expression=expr,
            expression_furigana=furigana,
            expression_reading=reading,
            main_definition=definition,
            sentence=(payload.sentence or "").strip(),
            glossary=glossary,
            card_type=card_type,
            pitch_position=pitch_pos,
            pitch_categories=pitch_cat,
            frequency=freq_html,
            freq_sort=freq_sort,
            misc_info=" · ".join(misc_parts),
            tags=list(self.config.default_tags or ["hiroba"]),
            language=lang,
            part_of_speech=part_of_speech,
        )
        try:
            note_id = self.services.anki.add_lapis_note(draft)
            # Optional background LLM pitch enrichment for Japanese words when no pitch dict matched
            if (
                self.config.llm_auto_pitch_after_add
                and lang == "ja"
                and card_type != CardType.SENTENCE
                and not pitch_pos
                and self.services.llm is not None
                and hasattr(self.services.llm, "analyze_pitch")
                and hasattr(self.services.anki, "update_note_fields")
                and (
                    (self.config.llm_api_key or "").strip()
                    or any(
                        h in (self.config.llm_base_url or "").lower()
                        for h in ("127.0.0.1", "localhost", "::1")
                    )
                )
            ):
                import threading
                from hiroba.ui.services import safe_parse_pitch_hint

                def _enrich() -> None:
                    try:
                        hint, is_va = self.services.llm.analyze_pitch(
                            expr, reading=reading, sentence=(payload.sentence or "").strip()
                        )
                        entries = safe_parse_pitch_hint(hint, reading=reading, source="AI", is_verb_or_adj=is_va)
                        p_html, p_cat = safe_format_pitch_fields(entries, reading, is_verb_or_adj=is_va)
                        if p_html:
                            self.services.anki.update_note_fields(
                                note_id,
                                {"PitchPosition": p_html, "PitchCategories": p_cat},
                                model_name=draft.model_name,
                            )
                            logger.info("[声调补充] 已为快捷卡片 #%d (%s) 回写声调: %s (%s)", note_id, expr, p_html, p_cat)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("[声调补充] 快捷卡片 #%d 失败: %s", note_id, exc)

                threading.Thread(target=_enrich, daemon=True).start()

            # Background word audio enrichment for quick-add cards
            cfg_audio_src = (self.config.audio_source or "auto").strip().lower()
            audio_enabled = cfg_audio_src != "none" and not (
                cfg_audio_src == "auto" and not getattr(self.config, "audio_enabled_sources", ["jpod101"])
            )
            if (
                audio_enabled
                and card_type != CardType.SENTENCE
                and hasattr(self.services.anki, "store_media_file_from_path")
                and hasattr(self.services.anki, "update_note_fields")
                and (self.services.audio is not None or self.services.db is not None)
            ):
                import threading
                from hiroba.ui.services import attach_audio_to_anki_note, resolve_word_audio_file

                pref_accent = getattr(self.config, "english_accent", "us") if lang == "en" else ""

                def _enrich_audio() -> None:
                    try:
                        audio_path, actual_src, _eff_r = resolve_word_audio_file(
                            expr,
                            reading=reading,
                            language=lang,
                            source=cfg_audio_src,
                            try_mdx=True,
                            db=self.services.db,
                            lookup_engine=self.services.lookup_engine,
                            audio_service=self.services.audio,
                            entries=exact_entries or None,
                            preferred_accent=pref_accent,
                        )
                        if audio_path is not None:
                            attached = attach_audio_to_anki_note(
                                self.services.anki,
                                note_id,
                                audio_path,
                                model_name=draft.model_name,
                                language=lang,
                            )
                            if attached is not None:
                                audio_field, stored = attached
                                logger.info(
                                    "[音频补充] 已为快捷卡片 #%d (%s) 回写音频: %s=[sound:%s] (%s)",
                                    note_id,
                                    expr,
                                    audio_field,
                                    stored,
                                    actual_src or "audio",
                                )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("[音频补充] 快捷卡片 #%d (%s) 失败: %s", note_id, expr, exc)

                threading.Thread(target=_enrich_audio, daemon=True).start()
            return {"ok": True, "note_id": note_id}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def _on_activate(self, _app: Adw.Application) -> None:
        win = self._ensure_main_window()
        self._sync_tray_and_hold()
        first = not self._initial_activate_done
        self._initial_activate_done = True

        if first and self._initial_action:
            act = self._initial_action
            self._initial_action = None
            GLib.idle_add(lambda n=act: (self.trigger_action(n), False)[1])
            return

        if first and self._start_minimized and self.config.minimize_to_tray:
            win.set_visible(False)
            return
        win.set_visible(True)
        win.present()

    def _on_shutdown(self, _app: Adw.Application) -> None:
        for sid in self._unix_signal_ids:
            try:
                GLib.source_remove(sid)
            except Exception:
                pass
        self._unix_signal_ids.clear()
        if self.tray is not None:
            try:
                self.tray.stop()
            except Exception:
                pass
            self.tray = None
        if self.services is None:
            return
        if self.services.bridge is not None:
            try:
                self.services.bridge.stop()
            except Exception:
                pass
        if self.services.db is not None:
            try:
                self.services.db.close()
            except Exception:
                pass
