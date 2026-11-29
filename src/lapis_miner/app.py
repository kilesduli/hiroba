"""Application wiring for Lapis Miner (GTK4 + Libadwaita)."""

from __future__ import annotations

import logging
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib

from lapis_miner.config import AppConfig
from lapis_miner.models import CapturePayload, CardType, LapisNoteDraft, LookupResult
from lapis_miner.ui.main_window import MainWindow, load_css
from lapis_miner.ui.services import (
    UIServices,
    safe_build_furigana,
    safe_format_frequency_fields,
    safe_format_glossary_html,
    safe_format_pitch_fields,
    summarize_compound_result,
    summarize_entry_text,
)

logger = logging.getLogger(__name__)


class LapisMinerApplication(Adw.Application):
    """Main Libadwaita application orchestrating services, bridge, and MainWindow."""

    def __init__(
        self,
        config: AppConfig | None = None,
        services: UIServices | None = None,
        application_id: str = "io.github.lapis_miner.App",
    ) -> None:
        super().__init__(
            application_id=application_id,
            flags=Gio.ApplicationFlags.DEFAULT_FLAGS,
        )
        self.config = config or (services.config if services is not None else AppConfig.load())
        self.services = services
        self.main_window: MainWindow | None = None
        self._bridge_host: str = self.config.bridge_host
        self._bridge_port: int = self.config.bridge_port
        self._bridge_enabled: bool = self.config.bridge_enabled

        self.connect("activate", self._on_activate)
        self.connect("shutdown", self._on_shutdown)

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
            from lapis_miner.yomitan import DictionaryDatabase, YomitanLookupEngine

            db = DictionaryDatabase(self.config.db_path)
            lookup_engine = YomitanLookupEngine(db)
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
        return self.services

    def _build_anki_client(self) -> Any | None:
        try:
            from lapis_miner.anki import AnkiConnectClient

            return AnkiConnectClient(
                url=self.config.ankiconnect_url,
                api_key=self.config.ankiconnect_api_key,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to initialize AnkiConnectClient: %s", exc)
            return None

    def _build_llm_client(self) -> Any | None:
        try:
            from lapis_miner.llm import LLMClient

            return LLMClient(self.config)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to initialize LLMClient: %s", exc)
            return None

    def _build_audio_service(self) -> Any | None:
        try:
            from lapis_miner.audio import AudioService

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
            from lapis_miner.bridge import BridgeServer

            bridge = BridgeServer(
                host=self._bridge_host,
                port=self._bridge_port,
                lookup_fn=self._bridge_lookup,
                lookup_prefix_fn=self._bridge_lookup_prefix,
                on_capture=self._bridge_on_capture,
                on_quick_add=self._bridge_on_quick_add,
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

        bridge_changed = (
            bool(new_config.bridge_enabled) != self._bridge_enabled
            or new_config.bridge_host != self._bridge_host
            or int(new_config.bridge_port) != self._bridge_port
        )
        if bridge_changed:
            self._start_or_update_bridge()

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

        reading = (payload.reading or "").strip()
        definition = (payload.definition or "").strip()
        glossary = ""
        pitch_pos = ""
        pitch_cat = ""
        freq_html = ""
        freq_sort = ""

        if self.services.lookup_engine is not None:
            try:
                res = self.services.lookup_engine.lookup(expr)
                if not reading and res.suggested_reading:
                    reading = res.suggested_reading
                if not definition:
                    if res.exact_entries:
                        definition = summarize_entry_text(res.exact_entries[0])
                    elif res.components:
                        definition = summarize_compound_result(res)
                if res.exact_entries:
                    glossary = safe_format_glossary_html(res.exact_entries)
                pitch_pos, pitch_cat = safe_format_pitch_fields(res.pitches, reading)
                freq_html, freq_sort = safe_format_frequency_fields(res.frequencies)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Quick-add lookup failed for %s: %s", expr, exc)

        furigana = safe_build_furigana(expr, reading)
        try:
            card_type = (
                CardType.SENTENCE
                if payload.is_sentence
                else CardType(self.config.default_card_type)
            )
        except ValueError:
            card_type = CardType.VOCAB

        misc_parts = [p for p in (payload.title.strip(), payload.url.strip()) if p]
        draft = LapisNoteDraft(
            deck_name=self.config.default_deck or "japanese",
            model_name=self.config.default_model or "Lapis",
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
            tags=list(self.config.default_tags or ["lapis-miner"]),
        )
        try:
            note_id = self.services.anki.add_lapis_note(draft)
            return {"ok": True, "note_id": note_id}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def _on_activate(self, _app: Adw.Application) -> None:
        load_css()
        services = self._ensure_services()
        if self.main_window is None:
            self.main_window = MainWindow(services=services, application=self)
        self.main_window.present()

    def _on_shutdown(self, _app: Adw.Application) -> None:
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
