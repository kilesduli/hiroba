"""Application wiring for Hiroba (GTK4 + Libadwaita)."""

from __future__ import annotations

from copy import deepcopy
import logging
import signal
import threading
import time
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib

from hiroba.config import AppConfig
from hiroba.models import CapturePayload, CardType, LookupResult, strip_bold_tags
from hiroba.services.card_builder import build_quick_add_draft, is_llm_configured
from hiroba.services.enrichment import (
    attach_audio_to_anki_note,
    enrich_note_pitch,
    enrich_note_sentence_translation,
    resolve_word_audio_file,
)
from hiroba.ui.async_runner import get_shared_executor
from hiroba.ui.main_window import MainWindow, load_css
from hiroba.ui.services import UIServices

logger = logging.getLogger(__name__)

APP_ACTION_NAMES: tuple[str, ...] = (
    "toggle-window",
    "clipboard-text",
    "ocr-screenshot",
    "ocr-clipboard",
    "open-settings",
    "quit",
)
_APP_ACTION_NAME_SET = frozenset(APP_ACTION_NAMES)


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
        self._bridge_token: str = self.config.bridge_token
        self._services_lock = threading.RLock()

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
        for name in APP_ACTION_NAMES:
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
            try:
                lookup_engine = YomitanLookupEngine(
                    db,
                    use_morphological=bool(self.config.use_morphological_tokenizer),
                    use_english_pos_tagger=bool(self.config.use_english_pos_tagger),
                )
            except TypeError:
                lookup_engine = YomitanLookupEngine(
                    db,
                    use_morphological=bool(self.config.use_morphological_tokenizer),
                )
                if hasattr(lookup_engine, "use_english_pos_tagger"):
                    lookup_engine.use_english_pos_tagger = bool(self.config.use_english_pos_tagger)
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

        def _warmup() -> None:
            t0 = time.monotonic()
            loaded = 0
            try:
                from hiroba.config import get_cache_dir
                from hiroba.net import prune_cache_dir

                cache_root = get_cache_dir()
                prune_cache_dir(cache_root / "audio", max_files=600, max_bytes=128 * 1024 * 1024)
                prune_cache_dir(cache_root / "screenshots", max_files=200, max_bytes=128 * 1024 * 1024)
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
        self._bridge_token = self.config.bridge_token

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
                auth_token=self._bridge_token,
            )
            bridge.start()
            self.services.bridge = bridge
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to start BridgeServer on %s:%s: %s", self._bridge_host, self._bridge_port, exc)

    @staticmethod
    def _close_client_quietly(client: Any | None) -> None:
        if client is not None and hasattr(client, "close"):
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass

    def _on_config_changed(self, new_config: AppConfig) -> None:
        old_clients: list[Any] = []
        with self._services_lock:
            self.config = new_config
            if self.services is None:
                return
            self.services.config = new_config
            old_anki = self.services.anki
            old_llm = self.services.llm
            old_audio = self.services.audio
            self.services.anki = self._build_anki_client()
            self.services.llm = self._build_llm_client()
            self.services.audio = self._build_audio_service()
            if old_anki is not self.services.anki:
                old_clients.append(old_anki)
            if old_llm is not self.services.llm:
                old_clients.append(old_llm)
            if old_audio is not self.services.audio:
                old_clients.append(old_audio)
            if self.services.lookup_engine is not None:
                if hasattr(self.services.lookup_engine, "use_morphological"):
                    self.services.lookup_engine.use_morphological = bool(
                        new_config.use_morphological_tokenizer
                    )
                if hasattr(self.services.lookup_engine, "use_english_pos_tagger"):
                    self.services.lookup_engine.use_english_pos_tagger = bool(
                        new_config.use_english_pos_tagger
                    )

            bridge_changed = (
                bool(new_config.bridge_enabled) != self._bridge_enabled
                or new_config.bridge_host != self._bridge_host
                or int(new_config.bridge_port) != self._bridge_port
                or (new_config.bridge_token or "") != (self._bridge_token or "")
            )
            if bridge_changed:
                self._start_or_update_bridge()
        for old_client in old_clients:
            self._close_client_quietly(old_client)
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

    def _bridge_lookup(self, text: str, sentence: str = "") -> LookupResult:
        with self._services_lock:
            engine = self.services.lookup_engine if self.services else None
        if engine is not None:
            if sentence:
                try:
                    return engine.lookup(text, sentence=sentence)
                except TypeError:
                    pass
            return engine.lookup(text)
        return LookupResult(query=text)

    def _bridge_lookup_prefix(self, text: str, offset: int = 0) -> LookupResult:
        with self._services_lock:
            engine = self.services.lookup_engine if self.services else None
        if engine is not None:
            return engine.lookup_sentence_prefix(text, offset)
        return LookupResult(query=text[offset:] if 0 < offset < len(text) else text)

    def _bridge_on_capture(self, payload: CapturePayload) -> None:
        GLib.idle_add(self._handle_capture_on_main_thread, payload)

    def _bridge_on_action(self, action_name: str) -> bool:
        name = (action_name or "").strip().lower()
        if name not in _APP_ACTION_NAME_SET:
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
        with self._services_lock:
            services = self.services
            cfg = deepcopy(self.config)
            anki = services.anki if services is not None else None
            lookup_engine = services.lookup_engine if services is not None else None
            llm = services.llm if services is not None else None
            audio_service = services.audio if services is not None else None
            db = services.db if services is not None else None

        if services is None or anki is None:
            return {"ok": False, "error": "AnkiConnect 未初始化"}

        expr = (payload.expression or "").strip()
        if not expr:
            return {"ok": False, "error": "词条为空"}

        exact_entries: list[Any] = []
        draft = build_quick_add_draft(
            payload,
            cfg,
            lookup_engine=lookup_engine,
            exact_entries_out=exact_entries,
        )
        try:
            note_id = anki.add_lapis_note(draft)
            executor = get_shared_executor()

            if (
                cfg.llm_auto_pitch_after_add
                and draft.language == "ja"
                and draft.card_type != CardType.SENTENCE
                and not draft.pitch_position
                and llm is not None
                and hasattr(llm, "analyze_pitch")
                and hasattr(anki, "update_note_fields")
                and is_llm_configured(cfg)
            ):
                def _enrich_pitch() -> None:
                    try:
                        p_html, p_cat = enrich_note_pitch(
                            note_id=note_id,
                            draft=draft,
                            llm=llm,
                            anki=anki,
                        )
                        if p_html:
                            logger.info(
                                "[声调补充] 已为快捷卡片 #%d (%s) 回写声调: %s (%s)",
                                note_id,
                                expr,
                                p_html,
                                p_cat,
                            )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("[声调补充] 快捷卡片 #%d 失败: %s", note_id, exc)

                executor.submit(_enrich_pitch)

            # Background whole-sentence translation enrichment parity with desktop UI
            raw_sent = (draft.sentence or "").strip()
            plain_sent = strip_bold_tags(raw_sent).strip()
            expr_plain = strip_bold_tags(draft.expression or "").strip()
            has_existing_tr = (
                bool((draft.sentence_translation or "").strip() or (draft.main_definition or "").strip())
                if draft.language == "en"
                else bool((draft.main_definition or "").strip())
            )
            if (
                getattr(cfg, "llm_auto_translate_sentence_after_add", False)
                and draft.card_type == CardType.SENTENCE
                and raw_sent
                and "<b>" not in raw_sent.lower()
                and (not expr_plain or expr_plain == plain_sent)
                and not has_existing_tr
                and llm is not None
                and hasattr(llm, "translate_sentence")
                and hasattr(anki, "update_note_fields")
                and is_llm_configured(cfg)
            ):
                target_lang = (cfg.llm_target_lang or "简体中文").strip()

                def _enrich_sentence_translation() -> None:
                    try:
                        tr = enrich_note_sentence_translation(
                            note_id=note_id,
                            draft=draft,
                            llm=llm,
                            anki=anki,
                            target_lang=target_lang,
                        )
                        if tr:
                            logger.info("[整句翻译] 已为快捷卡片 #%d 回写翻译: %s", note_id, tr)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("[整句翻译] 快捷卡片 #%d 失败: %s", note_id, exc)

                executor.submit(_enrich_sentence_translation)

            # Background word audio enrichment for quick-add cards
            cfg_audio_src = (cfg.audio_source or "auto").strip().lower()
            audio_enabled = cfg_audio_src != "none" and (
                draft.language == "en"
                or not (cfg_audio_src == "auto" and not getattr(cfg, "audio_enabled_sources", ["jpod101"]))
            )
            if (
                audio_enabled
                and draft.card_type != CardType.SENTENCE
                and hasattr(anki, "store_media_file_from_path")
                and hasattr(anki, "update_note_fields")
                and (audio_service is not None or db is not None)
            ):
                pref_accent = getattr(cfg, "english_accent", "us") if draft.language == "en" else ""

                def _enrich_audio() -> None:
                    try:
                        audio_path, actual_src, _eff_r = resolve_word_audio_file(
                            expr,
                            reading=draft.expression_reading,
                            language=draft.language,
                            source=cfg_audio_src,
                            try_mdx=True,
                            db=db,
                            lookup_engine=lookup_engine,
                            audio_service=audio_service,
                            entries=exact_entries or None,
                            preferred_accent=pref_accent,
                        )
                        if audio_path is not None:
                            attached = attach_audio_to_anki_note(
                                anki,
                                note_id,
                                audio_path,
                                model_name=draft.model_name,
                                language=draft.language,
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

                executor.submit(_enrich_audio)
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
        if self.services.audio is not None and hasattr(self.services.audio, "stop_playback"):
            try:
                self.services.audio.stop_playback()
            except Exception:
                pass
        self._close_client_quietly(self.services.audio)
        self._close_client_quietly(self.services.anki)
        self._close_client_quietly(self.services.llm)
        if self.services.db is not None:
            try:
                self.services.db.close()
            except Exception:
                pass
